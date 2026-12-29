"""Regression tests for current-branch PR discovery, reconciliation, merge safeguards, and --help quickstart."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from agent_pull_requests import __main__ as cli
from agent_pull_requests import (
    protocol_drivers,
    standalone_branch_discovery,
    standalone_cli,
    standalone_create_merge,
    standalone_mutations,
    standalone_worktree,
)
from agent_pull_requests.protocol_azure_devops import AzureDevOpsProtocolDriver
from agent_pull_requests.protocol_base import ResolvedToken
from agent_pull_requests.protocol_gitea import GiteaProtocolDriver
from agent_pull_requests.protocol_github import GitHubProtocolDriver
from agent_pull_requests.repo_config import ResolvedRepoConfig
from agent_pull_requests.watch_contract import PRSnapshot

HEAD_SHA = "b" * 40
GIT_BIN = shutil.which("git") or "git"


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(  # noqa: S603 - test git fixture command
        [GIT_BIN, *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_git_repo(
    path: Path,
    *,
    branch: str = "feat/demo",
    remote_url: str = "https://github.com/org/app.git",
) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", branch)
    _git(path, "config", "user.name", "Test User")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "remote", "add", "origin", remote_url)
    (path / "README.md").write_text("demo\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "initial")
    return path


class _DiscoveryFakeDriver:
    """Stub PRProtocolDriver with configurable open pulls and PR status fields."""

    def __init__(
        self,
        protocol: str = "github",
        *,
        open_pulls: list[dict[str, Any]] | None = None,
        status_overrides: dict[int, dict[str, Any]] | None = None,
    ) -> None:
        self.protocol = protocol
        self.open_pulls: list[dict[str, Any]] = list(open_pulls or [])
        self.status_overrides: dict[int, dict[str, Any]] = dict(status_overrides or {})
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def get_snapshot(self, repo: str, number: int, *, config: Any, token: Any = None) -> PRSnapshot:
        self.calls.append(("get_snapshot", {"repo": repo, "number": number}))
        st = self.get_status(repo, number, config=config)
        return PRSnapshot(
            pr_state="closed" if st["state"] != "OPEN" else "open",
            merged=st["state"] == "MERGED",
            head_sha=str(st.get("headRefOid") or HEAD_SHA),
            mergeable=str(st.get("mergeable") or "MERGEABLE"),
            review_decision=str(st.get("reviewDecision") or "APPROVED"),
            checks_state="success",
            updated_at="2026-12-28T12:00:00Z",
            provider=config.protocol,
        )

    def get_status(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
        self.calls.append(("get_status", {"repo": repo, "number": number}))
        base: dict[str, Any] = {
            "repo": repo,
            "number": number,
            "title": f"PR #{number}",
            "url": f"https://github.com/{repo}/pull/{number}",
            "state": "OPEN",
            "merged": False,
            "isDraft": False,
            "isCrossRepository": False,
            "headRepository": repo,
            "mergeable": "MERGEABLE",
            "reviewDecision": "APPROVED",
            "headRefName": "feat/demo",
            "baseRefName": config.default_branch,
            "headRefOid": HEAD_SHA,
            "updatedAt": "2026-12-28T12:00:00Z",
            "labels": [],
            "provider": config.protocol,
            "transport": f"direct-{config.protocol}",
        }
        base.update(self.status_overrides.get(number, {}))
        return base

    def list_pulls(
        self, repo: str, *, state: str = "open", limit: int = 30, config: Any, token: Any = None,
    ) -> list[dict[str, Any]]:
        self.calls.append(("list_pulls", {"repo": repo, "state": state, "limit": limit}))
        return list(self.open_pulls)

    def get_checks(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
        self.calls.append(("get_checks", {"repo": repo, "number": number}))
        return {
            "repo": repo,
            "number": number,
            "head_sha": HEAD_SHA,
            "state": "success",
            "checks": [
                {
                    "name": "ci/tests",
                    "status": "completed",
                    "conclusion": "success",
                    "url": "https://example.invalid/check/1",
                    "kind": "check_run",
                }
            ],
            "provider": config.protocol,
        }

    def get_threads(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
        self.calls.append(("get_threads", {"repo": repo, "number": number}))
        return {"repo": repo, "number": number, "threads": [], "issue_comments": [], "reviews": [], "provider": config.protocol}

    def merge_pull(
        self,
        repo: str,
        number: int,
        *,
        method: str = "squash",
        auto: bool = False,
        delete_branch: bool = False,
        expected_head_sha: str = "",
        automerge_label: str = "",
        config: Any,
        token: Any = None,
    ) -> dict[str, Any]:
        self.calls.append(("merge_pull", {"repo": repo, "number": number, "method": method, "auto": auto, "expected_head_sha": expected_head_sha}))
        return {"repo": repo, "number": number, "merged": not auto and not automerge_label, "method": method, "auto": auto}

    def post_comment(self, repo: str, number: int, body: str, *, config: Any, token: Any = None, **_kw: Any) -> dict[str, Any]:
        self.calls.append(("post_comment", {"repo": repo, "number": number, "body": body}))
        return {"repo": repo, "number": number, "id": "c1"}

    def submit_review(self, repo: str, number: int, *, event: str, body: str = "", config: Any, token: Any = None, **_kw: Any) -> dict[str, Any]:
        self.calls.append(("submit_review", {"repo": repo, "number": number, "event": event}))
        return {"repo": repo, "number": number, "event": event}


def _isolate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    drivers: dict[str, Any],
    *,
    pr_policy: dict[str, Any] | None = None,
) -> Path:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    state_root = tmp_path / "state"
    state_root.mkdir(parents=True, exist_ok=True)
    wt_root = home / ".agent-worktrees"
    wt_root.mkdir(parents=True, exist_ok=True)
    (wt_root / "config.yaml").write_text(
        yaml.safe_dump({
            "default_branch": "main",
            "protected_branches": ["main", "dev"],
            "pr": pr_policy if pr_policy is not None else {
                "enabled": True,
                "provider": "github",
                "merge_actor": "submitter-direct",
                "strategy": "pr-self-merge",
                "review_blocking": True,
                "hold_labels": ["do-not-merge"],
                "wip_title_prefixes": ["WIP:", "[WIP]"],
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("AGENT_WORKTREES_HOME", str(wt_root))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_DURABLE_HOME", raising=False)
    monkeypatch.delenv("AGENT_PULL_REQUESTS_PROJECT", raising=False)
    monkeypatch.delenv("AGENT_PULL_REQUESTS_WORKTREES_COMMAND", raising=False)
    monkeypatch.setattr(cli, "_WATCH_INVOCATION", None)
    monkeypatch.setattr(cli, "_state_root", lambda: state_root)
    monkeypatch.setattr(cli, "_watch_request", lambda *_a, **_kw: {"ok": False})
    monkeypatch.setattr(standalone_cli, "_try_daemon", lambda *_a, **_kw: None)
    monkeypatch.setattr(standalone_cli, "_fetch_from_master_if_covered", lambda *_a, **_kw: None)
    monkeypatch.setattr(standalone_cli, "_refine_config_from_master", lambda _a, _r, cfg, **_kw: (cfg, None))
    from agent_pull_requests import standalone_subscriptions

    monkeypatch.setattr(standalone_subscriptions, "refine_config_from_master", lambda _a, _r, cfg, **_kw: (cfg, None))
    protocol_drivers.clear_binding_caches()

    def _get(proto: str) -> Any:
        if proto not in drivers:
            raise AssertionError(f"unexpected protocol {proto!r}")
        return drivers[proto]

    monkeypatch.setattr(protocol_drivers, "get_protocol_driver", _get)
    monkeypatch.setattr(standalone_cli, "get_protocol_driver", _get)
    monkeypatch.setattr(standalone_create_merge, "get_protocol_driver", _get)
    monkeypatch.setattr(standalone_mutations, "get_protocol_driver", _get)
    monkeypatch.setattr(standalone_branch_discovery, "get_protocol_driver", _get)
    return home


def _write_worktree_record(home: Path, wt_path: Path, prs: list[dict[str, Any]], *, wt_id: str = "demo-wt-1234") -> Path:
    wt_dir = home / ".agent-worktrees" / "worktrees"
    wt_dir.mkdir(parents=True, exist_ok=True)
    record_path = wt_dir / f"{wt_id}.yaml"
    payload: dict[str, Any] = {
        "worktree_id": wt_id,
        "worktree_path": str(wt_path),
        "prs": prs,
    }
    if prs:
        payload["pr"] = dict(prs[-1])
    record_path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    return record_path


def _open_pr_item(number: int, *, branch: str = "feat/demo", repo: str = "org/app", base: str = "main", head_repo: str | None = None, cross_repo: bool = False) -> dict[str, Any]:
    return {
        "repo": repo,
        "number": number,
        "title": f"PR #{number}",
        "url": f"https://github.com/{repo}/pull/{number}",
        "state": "OPEN",
        "isCrossRepository": cross_repo,
        "headRepository": head_repo if head_repo is not None else repo,
        "headRefName": branch,
        "baseRefName": base,
        "headRefOid": HEAD_SHA,
        "provider": "github",
    }


@pytest.mark.parametrize(
    ("argv", "expected_call"),
    [
        (["status", "--json"], "get_status"),
        (["checks", "--json"], "get_checks"),
        (["threads", "--json"], "get_threads"),
        (["merge", "--now", "--json"], "merge_pull"),
    ],
)
def test_unique_branch_match_reconciles_missing_tracking_across_verbs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    expected_call: str,
) -> None:
    wt = _init_git_repo(tmp_path / "repo", branch="feat/demo")
    drv = _DiscoveryFakeDriver("github", open_pulls=[_open_pr_item(42, branch="feat/demo")])
    home = _isolate(tmp_path, monkeypatch, {"github": drv})
    rec = _write_worktree_record(home, wt, prs=[])
    monkeypatch.chdir(wt)

    assert cli.main(argv) == 0
    capsys.readouterr()
    assert any(name == expected_call and payload["number"] == 42 for name, payload in drv.calls)

    saved = yaml.safe_load(rec.read_text(encoding="utf-8"))
    assert saved["pr"]["number"] == 42
    assert saved["pr"]["repo"] == "org/app"
    assert saved["pr"]["branch"] == "feat/demo"
    assert saved["pr"]["state"] == "open"


def test_unique_branch_match_works_in_plain_checkout_without_creating_worktree_yaml(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    checkout = _init_git_repo(tmp_path / "plain", branch="feat/solo")
    drv = _DiscoveryFakeDriver("github", open_pulls=[_open_pr_item(88, branch="feat/solo")])
    home = _isolate(tmp_path, monkeypatch, {"github": drv})
    monkeypatch.chdir(checkout)

    assert cli.main(["status", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["number"] == 88
    assert not (home / ".agent-worktrees" / "worktrees").exists()


def test_stale_tracking_terminal_and_wrong_branch_reconcile_unique_open_pr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    wt = _init_git_repo(tmp_path / "repo", branch="feat/new")
    drv = _DiscoveryFakeDriver("github", open_pulls=[_open_pr_item(91, branch="feat/new")])
    home = _isolate(tmp_path, monkeypatch, {"github": drv})
    # Stale case 1: prior PR is terminal with terminal metadata; PR #91 also previously existed closed and reopened.
    rec = _write_worktree_record(
        home,
        wt,
        prs=[{
            "repo": "org/app",
            "number": 91,
            "state": "closed",
            "branch": "feat/new",
            "provider": "github",
            "url": "https://github.com/org/app/pull/91",
            "opened_at": "2026-12-27T00:00:00Z",
            "closed_at": "2026-12-27T01:00:00Z",
            "provider_confirmed_terminal": True,
        }],
    )
    monkeypatch.chdir(wt)

    assert cli.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["number"] == 91
    saved = yaml.safe_load(rec.read_text(encoding="utf-8"))
    assert saved["pr"]["number"] == 91
    assert saved["pr"]["state"] == "open"
    assert "closed_at" not in saved["pr"]
    assert "provider_confirmed_terminal" not in saved["pr"]

    # Stale case 2: tracking points to an open PR for a different branch.
    drv.open_pulls = [_open_pr_item(92, branch="feat/new")]
    _write_worktree_record(
        home,
        wt,
        prs=[{
            "repo": "org/app",
            "number": 10,
            "state": "open",
            "branch": "feat/old",
            "provider": "github",
            "opened_at": "2026-12-28T23:59:59Z",
        }],
    )
    assert cli.main(["checks", "--json"]) == 0
    checks_out = json.loads(capsys.readouterr().out)
    assert checks_out[0]["number"] == 92
    saved2 = yaml.safe_load(rec.read_text(encoding="utf-8"))
    assert saved2["pr"]["number"] == 92
    assert standalone_worktree.resolve_active_tracked_pr(wt, home=home) == ("org/app", 92)


@pytest.mark.parametrize(
    "argv",
    [
        ["status", "--json"],
        ["checks", "--json"],
        ["threads", "--json"],
        ["merge", "--now", "--json"],
    ],
)
def test_absent_match_reports_error_without_reconciling_or_mutating(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    wt = _init_git_repo(tmp_path / "repo", branch="feat/missing")
    drv = _DiscoveryFakeDriver("github", open_pulls=[_open_pr_item(50, branch="feat/other")])
    home = _isolate(tmp_path, monkeypatch, {"github": drv})
    rec = _write_worktree_record(home, wt, prs=[])
    before = rec.read_text(encoding="utf-8")
    monkeypatch.chdir(wt)

    assert cli.main(argv) == 2
    err = json.loads(capsys.readouterr().out)["error"]
    assert "no open pull request found" in err
    assert "feat/missing" in err
    assert rec.read_text(encoding="utf-8") == before
    assert not any(name == "merge_pull" for name, _ in drv.calls)


@pytest.mark.parametrize(
    "argv",
    [
        ["status", "--json"],
        ["checks", "--json"],
        ["threads", "--json"],
        ["merge", "--now", "--json"],
    ],
)
def test_ambiguous_match_reports_error_without_guessing_reconciling_or_mutating(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    wt = _init_git_repo(tmp_path / "repo", branch="feat/shared")
    drv = _DiscoveryFakeDriver(
        "github",
        open_pulls=[
            _open_pr_item(10, branch="feat/shared", base="main"),
            _open_pr_item(11, branch="feat/shared", base="dev"),
        ],
    )
    home = _isolate(tmp_path, monkeypatch, {"github": drv})
    rec = _write_worktree_record(home, wt, prs=[])
    before = rec.read_text(encoding="utf-8")
    monkeypatch.chdir(wt)

    assert cli.main(argv) == 2
    err = json.loads(capsys.readouterr().out)["error"]
    assert "ambiguous open pull requests" in err
    assert "#10" in err and "#11" in err
    assert rec.read_text(encoding="utf-8") == before
    assert not any(name == "merge_pull" for name, _ in drv.calls)


def test_exact_repo_excludes_forks_rejects_mismatched_repo_detached_head_and_no_live(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    wt = _init_git_repo(tmp_path / "repo", branch="feat/demo", remote_url="https://github.com/org/app.git")
    drv = _DiscoveryFakeDriver(
        "github",
        open_pulls=[
            _open_pr_item(21, branch="feat/demo", head_repo="forker/app", cross_repo=True),
            _open_pr_item(22, branch="feat/demo", head_repo="org/app", cross_repo=False),
        ],
    )
    _isolate(tmp_path, monkeypatch, {"github": drv})
    monkeypatch.chdir(wt)

    # Fork PR #21 is excluded; same-repo PR #22 is uniquely selected.
    assert cli.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["number"] == 22

    # Explicit mismatched --repo refuses branch discovery.
    assert cli.main(["status", "--repo", "org/other", "--json"]) == 2
    assert "does not match target repository" in json.loads(capsys.readouterr().out)["error"]

    # --no-live skips live branch discovery.
    drv.calls.clear()
    assert cli.main(["status", "--no-live", "--json"]) == 2
    assert "no active pull request recorded" in json.loads(capsys.readouterr().out)["error"]
    assert drv.calls == []

    # Detached HEAD refuses without guessing.
    _git(wt, "checkout", "--detach", "HEAD")
    assert cli.main(["status", "--json"]) == 2
    assert "detached HEAD" in json.loads(capsys.readouterr().out)["error"]


def test_unrelated_mutation_verbs_and_keyed_merge_refuse_untracked_checkout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    wt = _init_git_repo(tmp_path / "repo", branch="feat/demo")
    drv = _DiscoveryFakeDriver("github", open_pulls=[_open_pr_item(42, branch="feat/demo")])
    _isolate(tmp_path, monkeypatch, {"github": drv})
    monkeypatch.chdir(wt)

    for argv in (
        ["status", "--resolve-threads", "--json"],
        ["comment", "--body", "hello", "--json"],
        ["review", "--approve", "--json"],
        ["merge", "--now", "--key", "op-1", "--json"],
    ):
        assert cli.main(argv) == 2
        assert "no active pull request recorded" in json.loads(capsys.readouterr().out)["error"]
    assert drv.calls == []


def test_merge_safeguards_preserved_after_branch_discovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    wt = _init_git_repo(tmp_path / "repo", branch="feat/gated")
    drv = _DiscoveryFakeDriver("github", open_pulls=[_open_pr_item(77, branch="feat/gated")])

    # 1. Human-merge policy blocks automated merge even when branch PR is discovered.
    _isolate(tmp_path, monkeypatch, {"github": drv}, pr_policy={"enabled": True, "provider": "github"})
    monkeypatch.chdir(wt)
    assert cli.main(["merge", "--now", "--json"]) == 2
    assert "human" in json.loads(capsys.readouterr().out)["error"].lower()
    assert not any(name == "merge_pull" for name, _ in drv.calls)

    # 2. Consent policy blocks --now.
    _isolate(
        tmp_path,
        monkeypatch,
        {"github": drv},
        pr_policy={"enabled": True, "provider": "github", "automerge_label": "automerge", "strategy": "pr-consent"},
    )
    assert cli.main(["merge", "--now", "--json"]) == 2
    assert "consent" in json.loads(capsys.readouterr().out)["error"].lower()
    assert not any(name == "merge_pull" for name, _ in drv.calls)

    # 3. Draft, WIP, hold label, conflict, changes requested, and unapproved (review_blocking) all block merge.
    home = _isolate(tmp_path, monkeypatch, {"github": drv})
    rec = _write_worktree_record(home, wt, prs=[])
    for override, expected_substr in (
        ({"isDraft": True}, "draft"),
        ({"title": "WIP: pending"}, "wip"),
        ({"labels": ["do-not-merge"]}, "hold label"),
        ({"mergeable": "CONFLICTING"}, "conflict"),
        ({"reviewDecision": "CHANGES_REQUESTED"}, "changes_requested"),
        ({"reviewDecision": "REVIEW_REQUIRED"}, "review approval required"),
    ):
        drv.calls.clear()
        drv.status_overrides[77] = override
        assert cli.main(["merge", "--now", "--json"]) == 2
        assert expected_substr in json.loads(capsys.readouterr().out)["error"].lower()
        assert not any(name == "merge_pull" for name, _ in drv.calls)

    # 4. --dry-run does not mutate tracking YAML or call merge_pull.
    _write_worktree_record(home, wt, prs=[])
    before = rec.read_text(encoding="utf-8")
    drv.calls.clear()
    drv.status_overrides[77] = {"reviewDecision": "APPROVED", "isDraft": False, "labels": [], "mergeable": "MERGEABLE"}
    assert cli.main(["merge", "--now", "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["dry_run"] is True
    assert rec.read_text(encoding="utf-8") == before
    assert not any(name == "merge_pull" for name, _ in drv.calls)

    # 5. Shadow-only blocks merge mutation.
    _isolate(
        tmp_path,
        monkeypatch,
        {"github": drv},
        pr_policy={"enabled": True, "provider": "github", "merge_actor": "submitter-direct", "shadow_only": True},
    )
    drv.calls.clear()
    assert cli.main(["merge", "--now", "--json"]) == 1
    assert "shadow" in json.loads(capsys.readouterr().out)["error"].lower()
    assert not any(name == "merge_pull" for name, _ in drv.calls)


def test_real_linked_worktree_refuses_unguessed_worktree_branch_and_uses_verified_hint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bare_origin = tmp_path / "origin.git"
    bare_origin.mkdir()
    _git(bare_origin, "init", "--bare")

    anchor = _init_git_repo(tmp_path / "anchor", branch="main", remote_url="https://github.com/org/app.git")
    _git(anchor, "remote", "set-url", "--push", "origin", str(bare_origin))
    _git(anchor, "push", "-u", "origin", "main")

    linked_wt = tmp_path / "wt-linked"
    _git(anchor, "worktree", "add", "-b", "worktree/demo-1234", str(linked_wt), "main")
    (linked_wt / "change.txt").write_text("hi\n", encoding="utf-8")
    _git(linked_wt, "add", "change.txt")
    _git(linked_wt, "commit", "-m", "worktree change")

    # Actual publication pushes `<oid>:refs/heads/pr/...` which leaves worktree/* with no usable upstream.
    head_oid = _git(linked_wt, "rev-parse", "HEAD")
    _git(linked_wt, "push", "-u", "origin", f"{head_oid}:refs/heads/pr/demo-change-123456")

    drv = _DiscoveryFakeDriver("github", open_pulls=[_open_pr_item(61, branch="pr/demo-change-123456")])
    home = _isolate(tmp_path, monkeypatch, {"github": drv})
    monkeypatch.chdir(linked_wt)

    # Without tracking or non-default upstream, fail closed rather than guessing.
    assert cli.main(["status", "--json"]) == 2
    assert "no verified publication branch" in json.loads(capsys.readouterr().out)["error"]

    # Upstream pointing to default branch `main` is also rejected.
    _git(linked_wt, "config", "branch.worktree/demo-1234.remote", "origin")
    _git(linked_wt, "config", "branch.worktree/demo-1234.merge", "refs/heads/main")
    assert cli.main(["status", "--json"]) == 2
    assert "no verified publication branch" in json.loads(capsys.readouterr().out)["error"]

    # Stale terminal tracking from a DIFFERENT repository, provider, or endpoint is rejected.
    for bad_entry in (
        {"repo": "org/other-repo", "number": 60, "state": "closed", "branch": "pr/demo-change-123456"},
        {"repo": "org/app", "number": 60, "state": "closed", "provider": "gitea", "url": "https://forge.example.test/org/app/pulls/60", "branch": "pr/demo-change-123456"},
        {"repo": "org/app", "number": 60, "state": "closed", "provider": "github", "url": "https://ghe.example.test/org/app/pull/60", "branch": "pr/demo-change-123456"},
    ):
        _write_worktree_record(home, linked_wt, prs=[bad_entry])
        assert cli.main(["status", "--json"]) == 2
        assert "no verified publication branch" in json.loads(capsys.readouterr().out)["error"]

    # Stale terminal tracking carrying the verified matching publication branch resolves replacement PR #61.
    _write_worktree_record(
        home,
        linked_wt,
        prs=[{"repo": "org/app", "number": 60, "state": "closed", "provider": "github", "url": "https://github.com/org/app/pull/60", "branch": "pr/demo-change-123456"}],
    )
    assert cli.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["number"] == 61


def test_provider_native_source_repo_proof_and_pagination_completeness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tok = ResolvedToken(value="tok")

    # 1. GitHub: fork excluded, page-2 second match proven ambiguous, incomplete pagination rejected.
    gh = GitHubProtocolDriver()
    gh_cfg = ResolvedRepoConfig(repo="org/app", protocol="github", api_base="", perspective="author", default_branch="main")
    monkeypatch.setattr(gh, "_token", lambda _cfg, _t=None: tok)

    pages = [
        {
            "data": {"repository": {"pullRequests": {
                "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
                "nodes": [
                    {"number": 1, "url": "https://github.com/org/app/pull/1", "state": "OPEN", "isCrossRepository": True, "headRepository": {"nameWithOwner": "fork/app"}, "headRefName": "feat/x", "baseRefName": "main"},
                    {"number": 2, "url": "https://github.com/org/app/pull/2", "state": "OPEN", "isCrossRepository": False, "headRepository": {"nameWithOwner": "org/app"}, "headRefName": "feat/x", "baseRefName": "main"},
                ],
            }}}
        },
        {
            "data": {"repository": {"pullRequests": {
                "pageInfo": {"hasNextPage": False, "endCursor": None},
                "nodes": [
                    {"number": 3, "url": "https://github.com/org/app/pull/3", "state": "OPEN", "isCrossRepository": False, "headRepository": {"nameWithOwner": "org/app"}, "headRefName": "feat/x", "baseRefName": "dev"},
                ],
            }}}
        },
    ]
    monkeypatch.setattr(gh, "_graphql", lambda _q, _v, **_kw: pages.pop(0))
    matches, complete = standalone_branch_discovery._find_open_prs_for_branch(gh, "org/app", "feat/x", config=gh_cfg)
    assert complete is True and [m["number"] for m in matches] == [2, 3]

    # Exhausted GitHub pages with < 2 matches reports incomplete.
    monkeypatch.setattr(
        gh,
        "_graphql",
        lambda _q, _v, **_kw: {
            "data": {"repository": {"pullRequests": {"pageInfo": {"hasNextPage": True, "endCursor": "cx"}, "nodes": []}}}
        },
    )
    matches, complete = standalone_branch_discovery._find_open_prs_for_branch(gh, "org/app", "feat/x", config=gh_cfg)
    assert complete is False and matches == []

    # 2. Azure DevOps: forkSource excluded, clamped short page continues using skip+=len(batch).
    ado = AzureDevOpsProtocolDriver()
    ado_cfg = ResolvedRepoConfig(repo="Proj/App", protocol="azure-devops", api_base="https://dev.azure.com/org", perspective="author", default_branch="main")
    monkeypatch.setattr(ado, "_token", lambda _cfg, _t=None: tok)
    ado_seen_urls: list[str] = []
    ado_pages = [
        (200, {"value": [
            {"pullRequestId": 100, "status": "active", "sourceRefName": "refs/heads/feat/x", "targetRefName": "refs/heads/main", "repository": {"name": "App", "project": {"name": "Proj"}}, "forkSource": {"repository": {"name": "App"}}},
            {"pullRequestId": 201, "status": "active", "sourceRefName": "refs/heads/feat/x", "targetRefName": "refs/heads/main", "repository": {"name": "App", "project": {"name": "Proj"}}},
        ]}),
        (200, {"value": [
            {"pullRequestId": 202, "status": "active", "sourceRefName": "refs/heads/feat/x", "targetRefName": "refs/heads/dev", "repository": {"name": "App", "project": {"name": "Proj"}}},
        ]}),
    ]

    def _ado_req(_m: str, url: str, **_kw: Any) -> tuple[int, Any]:
        ado_seen_urls.append(url)
        return ado_pages.pop(0)

    monkeypatch.setattr(ado, "_request", _ado_req)
    matches, complete = standalone_branch_discovery._find_open_prs_for_branch(ado, "Proj/App", "feat/x", config=ado_cfg)
    assert complete is True and [m["number"] for m in matches] == [201, 202]
    assert "$skip=2" in ado_seen_urls[1]

    # 3. Gitea: clamped short page continues until empty page instead of stopping early.
    gt = GiteaProtocolDriver()
    gt_cfg = ResolvedRepoConfig(repo="org/app", protocol="gitea", api_base="https://forge.example.test", perspective="author", default_branch="main")
    monkeypatch.setattr(gt, "_token", lambda _cfg, _t=None: tok)
    gt_pages = [
        (200, [
            {"number": 300, "state": "open", "merged": False, "html_url": "https://forge.example.test/org/app/pulls/300", "head": {"ref": "feat/x", "repo": {"full_name": "fork/app"}}, "base": {"ref": "main", "repo": {"full_name": "org/app"}}},
            {"number": 401, "state": "open", "merged": False, "html_url": "https://forge.example.test/org/app/pulls/401", "head": {"ref": "feat/x", "repo": {"full_name": "org/app"}}, "base": {"ref": "main", "repo": {"full_name": "org/app"}}},
        ]),
        (200, [
            {"number": 402, "state": "open", "merged": False, "html_url": "https://forge.example.test/org/app/pulls/402", "head": {"ref": "feat/x", "repo": {"full_name": "org/app"}}, "base": {"ref": "dev", "repo": {"full_name": "org/app"}}},
        ]),
    ]
    monkeypatch.setattr(gt, "_request", lambda _m, _u, **_kw: gt_pages.pop(0))
    matches, complete = standalone_branch_discovery._find_open_prs_for_branch(gt, "org/app", "feat/x", config=gt_cfg)
    assert complete is True and [m["number"] for m in matches] == [401, 402]

    # Gitea short page followed by empty page proves unique completion; non-empty cap reports incomplete.
    gt_unique_pages = [
        (200, [
            {"number": 401, "state": "open", "merged": False, "html_url": "https://forge.example.test/org/app/pulls/401", "head": {"ref": "feat/x", "repo": {"full_name": "org/app"}}, "base": {"ref": "main", "repo": {"full_name": "org/app"}}},
        ]),
        (200, []),
    ]
    monkeypatch.setattr(gt, "_request", lambda _m, _u, **_kw: gt_unique_pages.pop(0))
    matches, complete = standalone_branch_discovery._find_open_prs_for_branch(gt, "org/app", "feat/x", config=gt_cfg)
    assert complete is True and [m["number"] for m in matches] == [401]

    monkeypatch.setattr(
        gt,
        "_request",
        lambda _m, _u, **_kw: (200, [{"number": 999, "state": "open", "merged": False, "html_url": "https://forge.example.test/org/app/pulls/999", "head": {"ref": "other", "repo": {"full_name": "org/app"}}, "base": {"ref": "main", "repo": {"full_name": "org/app"}}}]),
    )
    matches, complete = standalone_branch_discovery._find_open_prs_for_branch(gt, "org/app", "feat/x", config=gt_cfg)
    assert complete is False and matches == []


def test_reconcile_respects_endpoint_identity_and_aborts_on_concurrent_updates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    wt = _init_git_repo(tmp_path / "wt", branch="feat/demo", remote_url="https://forge-b.example.test/org/app.git")
    home = _isolate(tmp_path, monkeypatch, {})

    # 1. Matching PR #7 on forge-a (terminal) is NOT overwritten when reconciling PR #7 on forge-b.
    rec = _write_worktree_record(
        home,
        wt,
        prs=[{
            "repo": "org/app",
            "number": 7,
            "state": "closed",
            "provider": "gitea",
            "url": "https://forge-a.example.test/org/app/pulls/7",
            "head_observed_api_base": "https://forge-a.example.test",
            "branch": "feat/demo",
            "opened_at": "2026-12-27T00:00:00Z",
        }],
    )
    assert standalone_worktree.reconcile_discovered_tracked_pr(
        wt,
        repo="org/app",
        number=7,
        branch="feat/demo",
        url="https://forge-b.example.test/org/app/pulls/7",
        protocol="gitea",
        api_base="https://forge-b.example.test",
        local_branch="feat/demo",
        home=home,
    ) == "reconciled"
    saved = yaml.safe_load(rec.read_text(encoding="utf-8"))
    assert len(saved["prs"]) == 2
    assert saved["prs"][0]["url"] == "https://forge-a.example.test/org/app/pulls/7"
    assert saved["prs"][0]["state"] == "closed"
    assert saved["pr"]["url"] == "https://forge-b.example.test/org/app/pulls/7"
    assert saved["pr"]["state"] == "open"

    # 2. Concurrent fresh active PR for the same branch returns "conflict" and aborts merge.
    _write_worktree_record(
        home,
        wt,
        prs=[{
            "repo": "org/app",
            "number": 99,
            "state": "open",
            "provider": "gitea",
            "url": "https://forge-b.example.test/org/app/pulls/99",
            "head_observed_api_base": "https://forge-b.example.test",
            "branch": "feat/demo",
            "opened_at": "2026-12-28T10:00:00Z",
        }],
    )
    assert standalone_worktree.reconcile_discovered_tracked_pr(
        wt,
        repo="org/app",
        number=7,
        branch="feat/demo",
        url="https://forge-b.example.test/org/app/pulls/7",
        protocol="gitea",
        api_base="https://forge-b.example.test",
        local_branch="feat/demo",
        home=home,
    ) == "conflict"
    saved2 = yaml.safe_load(rec.read_text(encoding="utf-8"))
    assert saved2["pr"]["number"] == 99

    # End-to-end: concurrent tracking update during lookup aborts merge without calling merge_pull.
    wt_gh = _init_git_repo(tmp_path / "wt-race", branch="feat/race")

    class _RacingDriver(_DiscoveryFakeDriver):
        def list_pulls(self, repo: str, *, state: str = "open", limit: int = 30, config: Any, token: Any = None) -> list[dict[str, Any]]:
            _write_worktree_record(
                home,
                wt_gh,
                prs=[{"repo": "org/app", "number": 99, "state": "open", "branch": "feat/race", "provider": "github"}],
                wt_id="race-wt",
            )
            return super().list_pulls(repo, state=state, limit=limit, config=config, token=token)

    race_drv = _RacingDriver("github", open_pulls=[_open_pr_item(42, branch="feat/race")])
    home = _isolate(tmp_path, monkeypatch, {"github": race_drv})
    _write_worktree_record(home, wt_gh, prs=[], wt_id="race-wt")
    monkeypatch.chdir(wt_gh)
    assert cli.main(["merge", "--now", "--json"]) == 2
    assert "changed concurrently" in json.loads(capsys.readouterr().out)["error"]
    assert not any(name == "merge_pull" for name, _ in race_drv.calls)


def test_rediscover_after_authoritative_terminal_tracking_and_zero_extra_query_when_healthy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    wt = _init_git_repo(tmp_path / "wt-term", branch="feat/demo")
    drv = _DiscoveryFakeDriver(
        "github",
        open_pulls=[_open_pr_item(11, branch="feat/demo")],
        status_overrides={10: {"state": "CLOSED", "merged": False}},
    )
    home = _isolate(tmp_path, monkeypatch, {"github": drv})
    rec = _write_worktree_record(
        home,
        wt,
        prs=[{"repo": "org/app", "number": 10, "state": "open", "branch": "feat/demo", "provider": "github"}],
    )
    monkeypatch.chdir(wt)

    # 1. `status` sees #10 closed remotely -> rediscovers #11, reconciles tracking, and returns #11.
    assert cli.main(["status", "--json"]) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["number"] == 11 and st["state"] == "OPEN"
    saved = yaml.safe_load(rec.read_text(encoding="utf-8"))
    assert saved["pr"]["number"] == 11 and saved["pr"]["state"] == "open"

    # 2. Healthy open tracked PR #11 makes ZERO extra list_pulls queries.
    drv.calls.clear()
    assert cli.main(["status", "--json"]) == 0
    capsys.readouterr()
    assert not any(name == "list_pulls" for name, _ in drv.calls)

    # 3. Cached terminal observation in subscription store invalidates stale open YAML for `checks`.
    _write_worktree_record(
        home,
        wt,
        prs=[{"repo": "org/app", "number": 10, "state": "open", "branch": "feat/demo", "provider": "github"}],
    )
    drv.calls.clear()
    assert cli.main(["checks", "--json"]) == 0
    checks_out = json.loads(capsys.readouterr().out)
    assert checks_out[0]["number"] == 11

    # 4. `merge` on remotely-closed #10 rediscovers #11, verifies safeguards, and merges #11.
    _write_worktree_record(
        home,
        wt,
        prs=[{"repo": "org/app", "number": 12, "state": "open", "branch": "feat/demo", "provider": "github"}],
    )
    drv.status_overrides[12] = {"state": "CLOSED", "merged": False}
    drv.calls.clear()
    assert cli.main(["merge", "--now", "--json"]) == 0
    merged = json.loads(capsys.readouterr().out)
    assert merged["number"] == 11
    assert any(name == "merge_pull" and p["number"] == 11 for name, p in drv.calls)

    # 5. When #12 is merged/closed and NO replacement open PR exists, `status` still surfaces #12 cleanly.
    _write_worktree_record(
        home,
        wt,
        prs=[{"repo": "org/app", "number": 12, "state": "open", "branch": "feat/demo", "provider": "github"}],
    )
    drv.open_pulls = []
    assert cli.main(["status", "--json"]) == 0
    st_closed = json.loads(capsys.readouterr().out)
    assert st_closed["number"] == 12 and st_closed["state"] == "CLOSED"


def test_ineligible_paths_skip_staleness_probe_when_tracking_present(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    wt = _init_git_repo(tmp_path / "wt-skip", branch="feat/demo")
    drv = _DiscoveryFakeDriver("github")
    home = _isolate(tmp_path, monkeypatch, {"github": drv})
    _write_worktree_record(
        home,
        wt,
        prs=[{"repo": "org/app", "number": 42, "state": "open", "branch": "feat/demo", "provider": "github"}],
    )
    monkeypatch.chdir(wt)
    monkeypatch.setattr(
        standalone_branch_discovery,
        "tracked_entry_is_stale",
        lambda *_a, **_kw: pytest.fail("ineligible verb must not run staleness probe"),
    )
    assert cli.main(["status", "--no-live", "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["comment", "--body", "hi", "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["review", "--approve", "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["merge", "--now", "--key", "k-1", "--json"]) == 0
    capsys.readouterr()


def test_review_round2_fixes_master_reuse_dry_run_terminal_ghe_identity_and_same_second_reopen(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. `status` refines master config once and reuses the returned client.
    wt = _init_git_repo(tmp_path / "wt-r2", branch="feat/demo")
    drv = _DiscoveryFakeDriver(
        "github",
        open_pulls=[_open_pr_item(11, branch="feat/demo")],
        status_overrides={10: {"state": "CLOSED", "merged": False}},
    )
    home = _isolate(tmp_path, monkeypatch, {"github": drv})
    rec = _write_worktree_record(
        home,
        wt,
        prs=[{"repo": "org/app", "number": 10, "state": "open", "branch": "feat/demo", "provider": "github"}],
    )
    monkeypatch.chdir(wt)

    refine_calls = 0

    class _DummyMasterClient:
        def __init__(self) -> None:
            self.checks = 0

        def supports_dynamic_subscriptions(self) -> bool:
            self.checks += 1
            return False

    sentinel_client = _DummyMasterClient()

    def _counting_refine(_a: Any, _r: str, cfg: ResolvedRepoConfig, **_kw: Any) -> tuple[ResolvedRepoConfig, Any]:
        nonlocal refine_calls
        refine_calls += 1
        return cfg, sentinel_client

    monkeypatch.setattr(standalone_cli, "_refine_config_from_master", _counting_refine)
    assert cli.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["number"] == 11
    assert refine_calls == 1
    assert sentinel_client.checks >= 1

    # 2. `merge --dry-run` on remotely closed #12 (YAML still open, no cache) discovers #11 without writing YAML.
    _write_worktree_record(
        home,
        wt,
        prs=[{"repo": "org/app", "number": 12, "state": "open", "branch": "feat/demo", "provider": "github"}],
    )
    before_yaml = rec.read_text(encoding="utf-8")
    drv.status_overrides[12] = {"state": "CLOSED", "merged": False}
    drv.calls.clear()
    assert cli.main(["merge", "--now", "--dry-run", "--json"]) == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["dry_run"] is True
    assert dry_out["steps"][0]["number"] == 11
    assert any(name == "get_checks" and p["number"] == 11 for name, p in drv.calls)
    assert rec.read_text(encoding="utf-8") == before_yaml
    assert not any(name == "merge_pull" for name, _ in drv.calls)

    # Ambiguous replacement on `merge --dry-run` fails closed with dry_run envelope and no tracking write.
    drv.open_pulls = [_open_pr_item(11, branch="feat/demo", base="main"), _open_pr_item(13, branch="feat/demo", base="dev")]
    assert cli.main(["merge", "--now", "--dry-run", "--json"]) == 2
    amb_dry = json.loads(capsys.readouterr().out)
    assert amb_dry["ok"] is False and amb_dry["dry_run"] is True and "ambiguous" in amb_dry["error"]
    assert rec.read_text(encoding="utf-8") == before_yaml
    drv.open_pulls = [_open_pr_item(11, branch="feat/demo")]

    # 3. GHE origin preserves distinct same-number public github.com entry during reconciliation.
    wt_ghe = _init_git_repo(tmp_path / "wt-ghe", branch="feat/demo", remote_url="https://ghe.example.test/org/app.git")
    rec_ghe = _write_worktree_record(
        home,
        wt_ghe,
        wt_id="ghe-wt",
        prs=[{
            "repo": "org/app",
            "number": 7,
            "state": "closed",
            "provider": "github",
            "url": "https://github.com/org/app/pull/7",
            "branch": "feat/demo",
            "opened_at": "2026-12-27T00:00:00Z",
        }],
    )
    assert standalone_worktree.reconcile_discovered_tracked_pr(
        wt_ghe,
        repo="org/app",
        number=7,
        branch="feat/demo",
        url="https://ghe.example.test/org/app/pull/7",
        protocol="github",
        api_base="https://ghe.example.test/api/v3",
        local_branch="feat/demo",
        home=home,
    ) == "reconciled"
    saved_ghe = yaml.safe_load(rec_ghe.read_text(encoding="utf-8"))
    assert len(saved_ghe["prs"]) == 2
    assert saved_ghe["prs"][0]["url"] == "https://github.com/org/app/pull/7"
    assert saved_ghe["prs"][0]["state"] == "closed"
    assert saved_ghe["pr"]["url"] == "https://ghe.example.test/org/app/pull/7"
    assert saved_ghe["pr"]["state"] == "open"

    # 4. Same-second reopen with nonzero microseconds gets strictly greater opened_at than later stale entry.
    from datetime import datetime, timezone

    class _FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> _FrozenDateTime:
            return cls(2026, 12, 28, 10, 0, 5, 456789, tzinfo=tz or timezone.utc)

    wt_ts = _init_git_repo(tmp_path / "wt-ts", branch="feat/reopen")
    rec_ts = _write_worktree_record(
        home,
        wt_ts,
        wt_id="ts-wt",
        prs=[
            {"repo": "org/app", "number": 1, "state": "closed", "provider": "github", "url": "https://github.com/org/app/pull/1", "branch": "feat/reopen", "opened_at": "2026-12-28T09:00:00Z"},
            {"repo": "org/app", "number": 2, "state": "open", "provider": "github", "url": "https://github.com/org/app/pull/2", "branch": "feat/other", "opened_at": "2026-12-28T10:00:05Z"},
        ],
    )
    monkeypatch.setattr(standalone_worktree, "datetime", _FrozenDateTime)
    assert standalone_worktree.reconcile_discovered_tracked_pr(
        wt_ts,
        repo="org/app",
        number=1,
        branch="feat/reopen",
        url="https://github.com/org/app/pull/1",
        protocol="github",
        api_base="",
        local_branch="feat/reopen",
        home=home,
    ) == "reconciled"
    saved_ts = yaml.safe_load(rec_ts.read_text(encoding="utf-8"))
    assert saved_ts["prs"][0]["opened_at"] == "2026-12-28T10:00:06Z"
    assert standalone_worktree.resolve_active_tracked_pr(wt_ts, home=home) == ("org/app", 1)

    # 5. Endpoint-less Gitea/ADO hints are rejected even when repo slug and protocol match.
    gitea_cfg = ResolvedRepoConfig(repo="org/app", protocol="gitea", api_base="https://forge-b.example.test", perspective="author", default_branch="main")
    ado_cfg = ResolvedRepoConfig(repo="Proj/App", protocol="azure-devops", api_base="https://dev.azure.com/org-b", perspective="author", default_branch="main")
    assert standalone_branch_discovery._hint_matches_target(
        standalone_branch_discovery.PublicationHint(branch="pr/x", repo="org/app", protocol="gitea", api_base=""),
        gitea_cfg,
    ) is False
    assert standalone_branch_discovery._hint_matches_target(
        standalone_branch_discovery.PublicationHint(branch="pr/x", repo="Proj/App", protocol="azure-devops", api_base=""),
        ado_cfg,
    ) is False
    assert standalone_branch_discovery._hint_matches_target(
        standalone_branch_discovery.PublicationHint(branch="pr/x", repo="org/app", protocol="gitea", api_base="https://forge-b.example.test"),
        gitea_cfg,
    ) is True

    # 6. Case-sensitive Gitea deployment subpaths (/ForgeA vs /forgea) remain distinct during reconciliation.
    wt_case = _init_git_repo(tmp_path / "wt-case", branch="feat/case", remote_url="https://git.example.test/forgea/org/app.git")
    rec_case = _write_worktree_record(
        home,
        wt_case,
        wt_id="case-wt",
        prs=[{
            "repo": "org/app",
            "number": 7,
            "state": "closed",
            "provider": "gitea",
            "url": "https://git.example.test/ForgeA/org/app/pulls/7",
            "head_observed_api_base": "https://git.example.test/ForgeA",
            "branch": "feat/case",
            "opened_at": "2026-12-27T00:00:00Z",
        }],
    )
    assert standalone_worktree.reconcile_discovered_tracked_pr(
        wt_case,
        repo="org/app",
        number=7,
        branch="feat/case",
        url="https://git.example.test/forgea/org/app/pulls/7",
        protocol="gitea",
        api_base="https://git.example.test/forgea",
        local_branch="feat/case",
        home=home,
    ) == "reconciled"
    saved_case = yaml.safe_load(rec_case.read_text(encoding="utf-8"))
    assert len(saved_case["prs"]) == 2
    assert saved_case["prs"][0]["head_observed_api_base"] == "https://git.example.test/ForgeA"
    assert saved_case["pr"]["head_observed_api_base"] == "https://git.example.test/forgea"


def test_top_level_help_includes_three_line_quickstart_near_top() -> None:
    help_text = cli.build_parser().format_help()
    qs_idx = help_text.index("Quickstart:")
    pos_idx = help_text.index("positional arguments:")
    assert qs_idx < pos_idx

    block = help_text[qs_idx:pos_idx].strip().splitlines()
    assert block[0] == "Quickstart:"
    cmd_lines = [line.strip() for line in block[1:] if line.strip()]
    assert len(cmd_lines) == 3
    assert any("agent-pull-requests status" in line for line in cmd_lines)
    assert any("agent-pull-requests checks" in line for line in cmd_lines)
    assert any("agent-pull-requests merge --dry-run" in line for line in cmd_lines)
