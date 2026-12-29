"""Comprehensive tests for M5.3 standalone CLI verbs, automatic dynamic subscriptions,
multi-protocol routing, and zero ``agent-worktrees`` PR fallback."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from agent_pull_requests import __main__ as cli
from agent_pull_requests import (
    protocol_drivers,
    standalone_cli,
    standalone_create_merge,
    standalone_mutations,
    worktree_author,
)
from agent_pull_requests.dynamic_subscriptions import DynamicSubscriptionStore
from agent_pull_requests.watch_contract import PRSnapshot

HEAD_SHA = "a" * 40


class _FakeDriver:
    """In-memory multi-protocol PRProtocolDriver stub recording every call."""

    def __init__(self, protocol: str = "github") -> None:
        self.protocol = protocol
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.snapshot = PRSnapshot(
            pr_state="open",
            merged=False,
            head_sha=HEAD_SHA,
            mergeable="MERGEABLE",
            review_decision="APPROVED",
            checks_state="success",
            updated_at="2026-12-16T12:00:00Z",
            provider=protocol,
        )
        self.snapshots_queue: list[PRSnapshot] = []
        self.merged_on_merge = True

    def get_snapshot(self, repo: str, number: int, *, config: Any, token: Any = None) -> PRSnapshot:
        self.calls.append(("get_snapshot", {"repo": repo, "number": number, "protocol": config.protocol}))
        if self.snapshots_queue:
            return self.snapshots_queue.pop(0)
        return self.snapshot

    def get_status(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
        self.calls.append(("get_status", {"repo": repo, "number": number, "protocol": config.protocol}))
        snap = self.snapshot
        state = "MERGED" if snap.merged else ("CLOSED" if snap.pr_state == "closed" else "OPEN")
        return {
            "repo": repo,
            "number": number,
            "title": "Standalone PR",
            "url": f"https://example.invalid/{repo}/pull/{number}",
            "state": state,
            "merged": snap.merged,
            "isDraft": False,
            "mergeable": snap.mergeable,
            "reviewDecision": snap.review_decision,
            "headRefName": "feat/demo",
            "baseRefName": config.default_branch,
            "headRefOid": snap.head_sha,
            "updatedAt": snap.updated_at,
            "labels": [],
            "provider": config.protocol,
            "transport": f"direct-{config.protocol}",
        }

    def list_pulls(self, repo: str, *, state: str = "open", limit: int = 30, config: Any, token: Any = None) -> list[dict[str, Any]]:
        self.calls.append(("list_pulls", {"repo": repo, "state": state, "limit": limit, "protocol": config.protocol}))
        return [
            {
                "repo": repo,
                "number": 11,
                "title": "Direct driver PR",
                "url": f"https://example.invalid/{repo}/pull/11",
                "state": "OPEN",
                "isDraft": False,
                "mergeable": "MERGEABLE",
                "reviewDecision": "APPROVED",
                "headRefName": "feat/direct",
                "baseRefName": config.default_branch,
                "headRefOid": HEAD_SHA,
                "updatedAt": "2026-12-16T12:00:00Z",
                "author": "alice",
                "provider": config.protocol,
            }
        ]

    def get_checks(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
        self.calls.append(("get_checks", {"repo": repo, "number": number, "protocol": config.protocol}))
        return {
            "repo": repo,
            "number": number,
            "head_sha": HEAD_SHA,
            "state": "success",
            "checks": [
                {
                    "name": "ci/unit",
                    "status": "completed",
                    "conclusion": "success",
                    "url": "https://example.invalid/check/1",
                    "kind": "check_run",
                }
            ],
            "provider": config.protocol,
        }

    def get_diff(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
        self.calls.append(("get_diff", {"repo": repo, "number": number, "protocol": config.protocol}))
        return {"repo": repo, "number": number, "provider": config.protocol, "supported": True, "diff": "+line\n"}

    def get_threads(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
        self.calls.append(("get_threads", {"repo": repo, "number": number, "protocol": config.protocol}))
        return {
            "repo": repo,
            "number": number,
            "provider": config.protocol,
            "supported": True,
            "threads": [{"id": "PRRT_1", "is_resolved": False, "comments": [{"body": "nit"}]}],
        }

    def create_pull(
        self, repo: str, *, head: str, base: str, title: str, body: str = "", draft: bool = False,
        labels: tuple[str, ...] = (), config: Any, token: Any = None,
    ) -> dict[str, Any]:
        self.calls.append(("create_pull", {"repo": repo, "head": head, "base": base, "title": title, "body": body, "draft": draft, "protocol": config.protocol}))
        return {
            "repo": repo,
            "number": 42,
            "title": title,
            "url": f"https://example.invalid/{repo}/pull/42",
            "head": head,
            "base": base,
            "isDraft": draft,
            "provider": config.protocol,
        }

    def update_pull(
        self, repo: str, number: int, *, title: str | None = None, body: str | None = None,
        base: str | None = None, config: Any, token: Any = None,
    ) -> dict[str, Any]:
        self.calls.append(("update_pull", {"repo": repo, "number": number, "title": title, "body": body}))
        return {"repo": repo, "number": number, "title": title, "provider": config.protocol}

    def merge_pull(
        self, repo: str, number: int, *, method: str = "squash", auto: bool = False,
        delete_branch: bool = True, expected_head_sha: str = "", automerge_label: str = "",
        bypass_policy: bool = False, bypass_reason: str = "", config: Any, token: Any = None,
    ) -> dict[str, Any]:
        self.calls.append(("merge_pull", {"repo": repo, "number": number, "method": method, "auto": auto, "automerge_label": automerge_label}))
        return {
            "repo": repo,
            "number": number,
            "merged": self.merged_on_merge and not auto,
            "auto": auto,
            "method": method,
            "provider": config.protocol,
        }

    def close_pull(
        self, repo: str, number: int, *, comment: str = "", config: Any, token: Any = None,
    ) -> dict[str, Any]:
        self.calls.append(("close_pull", {"repo": repo, "number": number, "comment": comment}))
        return {"repo": repo, "number": number, "state": "closed", "provider": config.protocol}

    def mark_ready(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
        self.calls.append(("mark_ready", {"repo": repo, "number": number}))
        return {"repo": repo, "number": number, "isDraft": False, "provider": config.protocol}

    def post_comment(self, repo: str, number: int, body: str, *, config: Any, token: Any = None) -> dict[str, Any]:
        self.calls.append(("post_comment", {"repo": repo, "number": number, "body": body}))
        return {"repo": repo, "number": number, "id": 901, "body": body, "provider": config.protocol}

    def submit_review(
        self, repo: str, number: int, *, event: str, body: str = "", commit_sha: str = "",
        comments: tuple[dict[str, Any], ...] = (), config: Any, token: Any = None,
    ) -> dict[str, Any]:
        self.calls.append(("submit_review", {"repo": repo, "number": number, "event": event, "body": body, "commit_sha": commit_sha}))
        return {"repo": repo, "number": number, "event": event, "provider": config.protocol}

    def set_thread_resolved(
        self, repo: str, number: int, thread_id: str, *, resolved: bool, config: Any, token: Any = None,
    ) -> dict[str, Any]:
        self.calls.append(("set_thread_resolved", {"repo": repo, "number": number, "thread_id": thread_id, "resolved": resolved}))
        return {"repo": repo, "number": number, "thread_id": thread_id, "is_resolved": resolved, "provider": config.protocol}

    def request_review(
        self, repo: str, number: int, *, reviewer: str = "", config: Any, token: Any = None,
    ) -> dict[str, Any]:
        self.calls.append(("request_review", {"repo": repo, "number": number, "reviewer": reviewer}))
        return {"repo": repo, "number": number, "reviewer": reviewer, "provider": config.protocol}


def _isolate_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drivers: dict[str, _FakeDriver],
) -> Path:
    """Block ALL agent-worktrees lookups/spawns and route protocol drivers to in-memory fakes."""
    home = tmp_path / "home"
    state_root = tmp_path / "state"
    home.mkdir(exist_ok=True)
    state_root.mkdir(exist_ok=True)
    monkeypatch.setenv("AGENT_HOME", str(home))
    monkeypatch.setenv("AGENT_WORKTREES_HOME", str(home / ".agent-worktrees"))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_DURABLE_HOME", raising=False)
    monkeypatch.delenv("AGENT_PULL_REQUESTS_PROJECT", raising=False)
    monkeypatch.setenv("AGENT_PULL_REQUESTS_HOME", str(state_root))
    monkeypatch.delenv("AGENT_PULL_REQUESTS_WORKTREES_COMMAND", raising=False)
    monkeypatch.delenv("AGENT_PULL_REQUESTS_MASTER_CONFIG", raising=False)
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    monkeypatch.setattr(cli, "_WATCH_INVOCATION", None)
    monkeypatch.setattr(cli, "_watch_request", lambda *_a, **_k: {"error": "daemon not running"})

    orig_which = shutil.which
    monkeypatch.setattr(
        shutil, "which", lambda name, *a, **k: None if "worktrees" in str(name) else orig_which(name, *a, **k),
    )
    monkeypatch.setattr(
        worktree_author, "run_command", lambda *_a, **_k: pytest.fail("must never fall back to worktree_author"),
    )
    monkeypatch.setattr(
        cli, "_run_agent_worktrees_gh_raw", lambda *_a, **_k: pytest.fail("must never fall back to agent-worktrees repos gh"),
    )

    def _get(proto: str) -> Any:
        return drivers[proto]

    monkeypatch.setattr(protocol_drivers, "get_protocol_driver", _get)
    monkeypatch.setattr(standalone_cli, "get_protocol_driver", _get)
    monkeypatch.setattr(standalone_create_merge, "get_protocol_driver", _get)
    monkeypatch.setattr(standalone_mutations, "get_protocol_driver", _get)
    return state_root


def test_create_auto_enrolls_author_lifetime_subscription_and_abandon_retires_without_worktrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    drivers = {"github": _FakeDriver("github"), "gitea": _FakeDriver("gitea"), "azure-devops": _FakeDriver("azure-devops")}
    state_root = _isolate_env(tmp_path, monkeypatch, drivers)

    # 1. Create on an arbitrary GitHub repo without agent-worktrees on PATH:
    rc = cli.main([
        "create", "--repo", "org/alpha", "--head", "feat/x", "--title", "Add x @alice",
        "--body", "cc @bob", "--json",
    ])
    assert rc == 0
    created = json.loads(capsys.readouterr().out)
    assert created["number"] == 42
    assert created["subscription_scope"] == "pr"
    assert created["subscription_perspective"] == "author"
    assert "`@alice`" in drivers["github"].calls[-1][1]["title"]
    assert "`@bob`" in drivers["github"].calls[-1][1]["body"]

    store = DynamicSubscriptionStore(state_root=state_root, persist=True)
    subs = store.list_subscriptions(repo="org/alpha")
    assert len(subs) == 1
    assert subs[0]["scope"] == "pr"
    assert subs[0]["perspective"] == "author"
    assert subs[0]["number"] == 42

    # 2. One-off status/checks reads do NOT downgrade an existing `pr` lifetime subscription to `temp`:
    assert cli.main(["status", "--repo", "org/alpha", "--number", "42", "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["checks", "--repo", "org/alpha", "--number", "42", "--format", "jsonl"]) == 0
    chk_row = json.loads(capsys.readouterr().out.strip())
    assert chk_row["name"] == "ci/unit"
    subs_after_reads = DynamicSubscriptionStore(state_root=state_root, persist=True).list_subscriptions(repo="org/alpha")
    assert len(subs_after_reads) == 1
    assert subs_after_reads[0]["scope"] == "pr"

    # 3. Abandon without --confirm refuses with exit code 2 and keeps subscription alive:
    assert cli.main(["abandon", "--repo", "org/alpha", "--number", "42", "--reason", "superseded", "--json"]) == 2
    capsys.readouterr()
    assert len(DynamicSubscriptionStore(state_root=state_root, persist=True).list_subscriptions(repo="org/alpha")) == 1

    # 4. Abandon with --confirm closes via driver AND retires the dynamic subscription:
    assert cli.main([
        "abandon", "--repo", "org/alpha", "--number", "42", "--reason", "superseded", "--confirm", "--json",
    ]) == 0
    abandoned = json.loads(capsys.readouterr().out)
    assert abandoned["retired_subscriptions"]
    assert DynamicSubscriptionStore(state_root=state_root, persist=True).list_subscriptions(repo="org/alpha") == []
    all_subs = DynamicSubscriptionStore(state_root=state_root, persist=True).list_subscriptions(
        repo="org/alpha", include_retired=True,
    )
    assert all_subs[0]["state"] == "abandoned"


def test_one_off_commands_create_temp_subscriptions_and_review_tasks_enroll_reviewer_lifetime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    drivers = {"github": _FakeDriver("github"), "gitea": _FakeDriver("gitea"), "azure-devops": _FakeDriver("azure-devops")}
    state_root = _isolate_env(tmp_path, monkeypatch, drivers)

    # 1. One-off `list` on arbitrary Gitea repo -> `scope="temp"` whole-repo subscription:
    assert cli.main([
        "list", "--repo", "team/service", "--protocol", "gitea",
        "--api-base", "https://gitea.example.test", "--format", "jsonl",
    ]) == 0
    row = json.loads(capsys.readouterr().out.strip())
    assert row["number"] == 11
    assert row["head_branch"] == "feat/direct"

    store = DynamicSubscriptionStore(state_root=state_root, persist=True)
    gitea_subs = store.list_subscriptions(repo="team/service")
    assert len(gitea_subs) == 1
    assert gitea_subs[0]["scope"] == "temp"
    assert gitea_subs[0]["protocol"] == "gitea"
    assert gitea_subs[0]["api_base"] == "https://gitea.example.test"

    # 2. One-off `status` on arbitrary ADO PR -> `scope="temp"` PR subscription:
    assert cli.main([
        "status", "--repo", "Proj/App", "--number", "9", "--protocol", "azure-devops",
        "--api-base", "https://dev.azure.com/demo-org", "--json",
    ]) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["provider"] == "azure-devops"
    ado_subs = DynamicSubscriptionStore(state_root=state_root, persist=True).list_subscriptions(repo="Proj/App")
    assert len(ado_subs) == 1 and ado_subs[0]["scope"] == "temp" and ado_subs[0]["number"] == 9

    # 3. Single-PR review tasks (`threads`, `review`, `resolve-thread`, `reopen-thread`) enroll `scope="pr", perspective="reviewer"`:
    assert cli.main(["threads", "--repo", "org/review-target", "--number", "7", "--json"]) == 0
    capsys.readouterr()
    assert cli.main([
        "review", "--repo", "org/review-target", "--number", "7", "--approve",
        "--body", "looks good @author", "--json",
    ]) == 0
    rev = json.loads(capsys.readouterr().out)
    assert rev["subscription_scope"] == "pr"
    assert rev["subscription_perspective"] == "reviewer"
    assert "`@author`" in drivers["github"].calls[-1][1]["body"]

    assert cli.main([
        "resolve-thread", "--repo", "org/review-target", "--number", "7", "--thread", "PRRT_1", "--json",
    ]) == 0
    capsys.readouterr()
    assert cli.main([
        "reopen-thread", "--repo", "org/review-target", "--number", "7", "--thread", "PRRT_1", "--json",
    ]) == 0
    capsys.readouterr()

    rev_subs = DynamicSubscriptionStore(state_root=state_root, persist=True).list_subscriptions(
        repo="org/review-target", perspective="reviewer",
    )
    assert len(rev_subs) == 1
    assert rev_subs[0]["scope"] == "pr"
    assert rev_subs[0]["number"] == 7

    # 4. Closing or merging the reviewed PR retires the reviewer subscription:
    assert cli.main(["merge", "--repo", "org/review-target", "--number", "7", "--json"]) == 0
    merged = json.loads(capsys.readouterr().out)
    assert merged["merged"] is True
    assert merged["retired_subscriptions"]
    assert DynamicSubscriptionStore(state_root=state_root, persist=True).list_subscriptions(repo="org/review-target") == []


def test_wait_cursor_merge_auto_and_all_author_verbs_standalone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    drivers = {"github": _FakeDriver("github"), "gitea": _FakeDriver("gitea"), "azure-devops": _FakeDriver("azure-devops")}
    state_root = _isolate_env(tmp_path, monkeypatch, drivers)
    gh = drivers["github"]

    # Cursor + transition wait (`--until approved`):
    assert cli.main(["cursor", "--repo", "org/app", "--number", "5"]) == 0
    cur = capsys.readouterr().out.strip()
    assert cur.startswith("cur1.")

    gh.snapshots_queue = [
        PRSnapshot("open", False, HEAD_SHA, "MERGEABLE", "", "pending", "2026-12-16T12:00:00Z", "github"),
        PRSnapshot("open", False, HEAD_SHA, "MERGEABLE", "APPROVED", "success", "2026-12-16T12:01:00Z", "github"),
    ]
    monkeypatch.setattr("agent_pull_requests.__main__.time.sleep", lambda _s: None)
    assert cli.main([
        "wait", "--repo", "org/app", "--number", "5", "--until", "approved", "--interval", "0", "--timeout", "10", "--json",
    ]) == 0
    waited = json.loads(capsys.readouterr().out)
    assert "approved" in waited["transitions"]
    assert waited["timedOut"] is False

    # Re-arming wait --since <approved-cursor> --until approved must NOT spin immediately when unchanged:
    approved_cursor = waited["cursor"]
    gh.snapshots_queue = [
        PRSnapshot("open", False, HEAD_SHA, "MERGEABLE", "APPROVED", "success", "2026-12-16T12:01:00Z", "github"),
    ]
    assert cli.main([
        "wait", "--repo", "org/app", "--number", "5",
        "--since", approved_cursor, "--until", "approved", "--interval", "0", "--timeout", "0", "--json",
    ]) == 3
    assert json.loads(capsys.readouterr().out)["timedOut"] is True

    # Unknown --until token fails closed with exit 2:
    assert cli.main([
        "wait", "--repo", "org/app", "--number", "5", "--until", "bogus_event", "--json",
    ]) == 2
    capsys.readouterr()

    # `merge --auto` enrolls `pr/author` lifetime subscription while open:
    assert cli.main(["merge", "--repo", "org/app", "--number", "5", "--auto", "--json"]) == 0
    auto_res = json.loads(capsys.readouterr().out)
    assert auto_res["auto"] is True
    assert auto_res["subscription_id"]

    # `ready`, `nudge`, `comment`, `update`, `diff`, `bar`, `author-capabilities`, `close`:
    assert cli.main(["ready", "--repo", "org/app", "--number", "5", "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["nudge", "--repo", "org/app", "--number", "5", "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["comment", "--repo", "org/app", "--number", "5", "--body", "hi @dev", "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["update", "--repo", "org/app", "--number", "5", "--title", "New title", "--reviewer", "octo", "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["diff", "--repo", "org/app", "--number", "5", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["diff"] == "+line\n"
    assert cli.main(["bar", "--repo", "org/app", "--number", "5", "--json"]) == 2
    capsys.readouterr()
    assert cli.main(["rounds", "--repo", "org/app", "--number", "5", "--json"]) == 2
    capsys.readouterr()
    assert cli.main(["research", "--repo", "org/app", "--json"]) == 2
    capsys.readouterr()
    assert cli.main(["complete", "--repo", "org/app", "--json"]) == 2
    capsys.readouterr()
    assert cli.main(["author-capabilities", "--repo", "org/app", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["standalone"] is True

    # `close --confirm` with `--expected-head` fence mismatch refuses, then succeeds with matching SHA:
    assert cli.main([
        "close", "--repo", "org/app", "--number", "5", "--expected-head", "b" * 40, "--confirm", "--json",
    ]) == 2
    capsys.readouterr()
    assert cli.main([
        "close", "--repo", "org/app", "--number", "5", "--expected-head", HEAD_SHA, "--confirm", "--json",
    ]) == 0
    closed = json.loads(capsys.readouterr().out)
    assert closed["state"] == "closed"
    assert DynamicSubscriptionStore(state_root=state_root, persist=True).list_subscriptions(repo="org/app") == []


def test_local_worktree_yaml_resolution_mismatch_guard_and_set_without_worktrees_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    drivers = {"github": _FakeDriver("github"), "gitea": _FakeDriver("gitea"), "azure-devops": _FakeDriver("azure-devops")}
    _isolate_env(tmp_path, monkeypatch, drivers)

    home = tmp_path / "home"
    wt_checkout = tmp_path / "wt-alpha"
    wt_checkout.mkdir()
    wt_dir = home / ".demo-proj" / "worktrees"
    wt_dir.mkdir(parents=True)
    record_path = wt_dir / "swift-gear-1234.yaml"
    record_path.write_text(
        yaml.safe_dump({
            "worktree_id": "swift-gear-1234",
            "worktree_path": str(wt_checkout),
            "prs": [{"repo": "org/a", "number": 55, "state": "open", "branch": "feat/a"}],
        }),
        encoding="utf-8",
    )
    (home / ".agent-worktrees").mkdir(parents=True, exist_ok=True)
    (home / ".agent-worktrees" / "repos.yaml").write_text(
        yaml.safe_dump({"repos": {"demo-proj": {"remote": "https://github.com/org/a.git"}}}),
        encoding="utf-8",
    )

    monkeypatch.chdir(wt_checkout)
    # Infers active PR (org/a #55) directly from YAML without calling agent-worktrees:
    assert cli.main(["status", "--json"]) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["repo"] == "org/a" and st["number"] == 55

    # Refuses explicit mismatched --repo when --number is omitted:
    assert cli.main(["merge", "--repo", "org/b", "--json"]) == 2
    assert "org/a" in json.loads(capsys.readouterr().out)["error"]

    # `set` updates local YAML atomically without calling agent-worktrees set-pr:
    assert cli.main(["set", "--number", "55", "--state", "merged", "--json"]) == 0
    updated = json.loads(capsys.readouterr().out)
    assert updated["ok"] is True
    reloaded = yaml.safe_load(record_path.read_text(encoding="utf-8"))
    assert reloaded["pr"]["state"] == "merged"

    # `status --all` reads local YAML directly:
    assert cli.main(["status", "--all", "--json"]) == 0
    all_out = json.loads(capsys.readouterr().out)
    assert all_out["has_pr"] is True and all_out["prs"][0]["number"] == 55


def test_local_checkout_create_pushes_branch_and_subscribes_without_worktrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    drivers = {"github": _FakeDriver("github"), "gitea": _FakeDriver("gitea"), "azure-devops": _FakeDriver("azure-devops")}
    state_root = _isolate_env(tmp_path, monkeypatch, drivers)

    repo_dir = tmp_path / "local-repo"
    repo_dir.mkdir()
    git_exe = shutil.which("git")
    assert git_exe is not None
    for git_args in (
        ["init", "-b", "main"],
        ["config", "user.email", "test@example.invalid"],
        ["config", "user.name", "Test"],
        ["remote", "add", "origin", "https://github.com/org/local.git"],
    ):
        subprocess.run([git_exe, "-C", str(repo_dir), *git_args], check=True, capture_output=True)  # noqa: S603
    (repo_dir / "README.md").write_text("hello\n", encoding="utf-8")
    for git_args in (
        ["add", "README.md"],
        ["commit", "-m", "initial"],
        ["checkout", "-b", "feat/standalone"],
    ):
        subprocess.run([git_exe, "-C", str(repo_dir), *git_args], check=True, capture_output=True)  # noqa: S603
    (repo_dir / "a.txt").write_text("change\n", encoding="utf-8")
    for git_args in (["add", "a.txt"], ["commit", "-m", "Add standalone change"]):
        subprocess.run([git_exe, "-C", str(repo_dir), *git_args], check=True, capture_output=True)  # noqa: S603

    pushed: list[str] = []

    def _fake_push(
        branch: str,
        *,
        cwd: Path | None = None,
        remote: str = "origin",
        dry_run: bool = False,
        expected_head: str | None = None,
        expected_remote_head: str | None = None,
        **_extra: Any,
    ) -> dict[str, Any]:
        del cwd, dry_run, expected_head, expected_remote_head
        pushed.append(branch)
        return {"pushed": True, "branch": branch, "remote": remote, "head_sha": HEAD_SHA}

    monkeypatch.setattr(standalone_create_merge, "git_push_branch", _fake_push)
    monkeypatch.chdir(repo_dir)
    assert cli.main(["create", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert pushed == ["feat/standalone"]
    assert out["repo"] == "org/local"
    assert out["title"] == "Add standalone change"
    assert out["subscription_scope"] == "pr"
    assert out["subscription_perspective"] == "author"
    subs = DynamicSubscriptionStore(state_root=state_root, persist=True).list_subscriptions(repo="org/local")
    assert len(subs) == 1 and subs[0]["scope"] == "pr" and subs[0]["number"] == 42


def test_review_round1_guards_holds_consent_label_selectors_and_terminal_snapshot_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Regression coverage for Copilot review findings on CE#16623."""
    drivers = {"github": _FakeDriver("github"), "gitea": _FakeDriver("gitea"), "azure-devops": _FakeDriver("azure-devops")}
    state_root = _isolate_env(tmp_path, monkeypatch, drivers)
    gh = drivers["github"]

    # 1. Unsupported --config, --operation-id, guarded thread flags, and --creation fail closed (exit 2):
    assert cli.main(["ready", "--repo", "org/app", "--number", "5", "--config", "missing.yaml", "--json"]) == 2
    capsys.readouterr()
    assert cli.main(["comment", "--repo", "org/app", "--number", "5", "--body", "hi", "--operation-id", "op1", "--json"]) == 2
    capsys.readouterr()
    assert cli.main(["review", "--repo", "org/app", "--number", "5", "--approve", "--operation-id", "op2", "--json"]) == 2
    capsys.readouterr()
    assert cli.main(["close", "--repo", "org/app", "--number", "5", "--confirm", "--operation-id", "op3", "--json"]) == 2
    capsys.readouterr()
    assert cli.main([
        "resolve-thread", "--repo", "org/app", "--number", "5", "--thread", "PRRT_1",
        "--expected-candidate", "sha256:" + "a" * 64, "--json",
    ]) == 2
    capsys.readouterr()
    assert cli.main(["abandon", "--creation", "attempt-1", "--reason", "dup", "--confirm", "--json"]) == 2
    capsys.readouterr()

    # 2. Label-consent merge passes auto=False + automerge_label on GitHub/Gitea and enforces hold labels:
    home = tmp_path / "home"
    (home / ".agent-worktrees").mkdir(parents=True, exist_ok=True)
    (home / ".agent-worktrees" / "config.yaml").write_text(
        yaml.safe_dump({
            "pr": {
                "provider": "github",
                "automerge_label": "auto-merge",
                "hold_labels": ["do-not-merge"],
            }
        }),
        encoding="utf-8",
    )
    gh.merged_on_merge = False
    assert cli.main(["merge", "--repo", "org/app", "--number", "9", "--consent", "--json"]) == 0
    capsys.readouterr()
    merge_call = [c for c in gh.calls if c[0] == "merge_pull"][-1][1]
    assert merge_call["auto"] is False
    assert merge_call["automerge_label"] == "auto-merge"

    # 3. Terminal wait preserves "merged" retirement state and last_snapshot (not "abandoned"):
    gh.snapshots_queue = [
        PRSnapshot("closed", True, HEAD_SHA, "MERGEABLE", "APPROVED", "success", "2026-12-16T12:05:00Z", "github"),
    ]
    assert cli.main(["wait", "--repo", "org/app", "--number", "9", "--interval", "0", "--timeout", "1", "--json"]) == 0
    capsys.readouterr()
    all_subs = DynamicSubscriptionStore(state_root=state_root, persist=True).list_subscriptions(
        repo="org/app", include_retired=True,
    )
    assert all_subs[0]["state"] == "merged"
    assert all_subs[0]["last_snapshot"]["merged"] is True

    # 4. Worktree tracking: unmatched `set --pr` fails closed, legacy `pr` block is preserved,
    #    abandoned PRs do not shadow open PRs, and omitted per-PR repo inherits from record:
    wt_checkout = tmp_path / "wt-legacy"
    wt_checkout.mkdir()
    wt_dir = home / ".agent-worktrees" / "worktrees"
    wt_dir.mkdir(parents=True, exist_ok=True)
    legacy_file = wt_dir / "legacy-wt.yaml"
    legacy_file.write_text(
        yaml.safe_dump({
            "worktree_id": "legacy-wt",
            "worktree_path": str(wt_checkout),
            "repo": "org/inherited",
            "pr": {"number": 12, "state": "open", "branch": "feat/leg", "url": "https://example.invalid/12"},
        }),
        encoding="utf-8",
    )
    monkeypatch.chdir(wt_checkout)
    assert cli.main(["set", "--pr", "999", "--state", "merged", "--json"]) == 2
    capsys.readouterr()
    assert cli.main(["set", "--state", "merged", "--json"]) == 0
    capsys.readouterr()
    reloaded = yaml.safe_load(legacy_file.read_text(encoding="utf-8"))
    assert reloaded["pr"]["number"] == 12
    assert reloaded["pr"]["url"] == "https://example.invalid/12"
    assert reloaded["pr"]["state"] == "merged"

    # Active PR skips abandoned entries:
    legacy_file.write_text(
        yaml.safe_dump({
            "worktree_id": "legacy-wt",
            "worktree_path": str(wt_checkout),
            "repo": "org/inherited",
            "prs": [
                {"number": 12, "state": "open", "opened_at": "2026-12-16T10:00:00Z"},
                {"number": 13, "state": "abandoned", "opened_at": "2026-12-16T11:00:00Z"},
            ],
        }),
        encoding="utf-8",
    )
    assert cli.main(["status", "--json"]) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["repo"] == "org/inherited" and st["number"] == 12

    # 5. Unsupported diff returns nonzero exit code:
    class _UnsupportedDiffDriver(_FakeDriver):
        def get_diff(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
            return {"repo": repo, "number": number, "provider": "azure-devops", "supported": False, "error": "no unified diff", "diff": ""}

    drivers["azure-devops"] = _UnsupportedDiffDriver("azure-devops")
    assert cli.main([
        "diff", "--repo", "Proj/App", "--number", "3",
        "--protocol", "azure-devops", "--api-base", "https://dev.azure.com/demo", "--json",
    ]) == 1
    assert json.loads(capsys.readouterr().out)["supported"] is False


def test_review_round2_wait_edge_cases_merge_policy_work_item_and_nudge_outcomes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Regression coverage for Copilot Round 2 review findings on CE#16623."""
    drivers = {"github": _FakeDriver("github"), "gitea": _FakeDriver("gitea"), "azure-devops": _FakeDriver("azure-devops")}
    state_root = _isolate_env(tmp_path, monkeypatch, drivers)
    gh = drivers["github"]
    monkeypatch.setattr("agent_pull_requests.__main__.time.sleep", lambda _s: None)

    # 1. Without --since, wait --until merged succeeds immediately on an already-merged PR:
    gh.snapshots_queue = [
        PRSnapshot("closed", True, HEAD_SHA, "MERGEABLE", "APPROVED", "success", "2026-12-16T12:00:00Z", "github"),
    ]
    assert cli.main([
        "wait", "--repo", "org/fast", "--number", "2", "--until", "merged", "--interval", "0", "--timeout", "1", "--json",
    ]) == 0
    fast_out = json.loads(capsys.readouterr().out)
    assert "merged" in fast_out["transitions"]

    # 2. Checks transition success -> pending -> success on same head still fires checks_succeeded:
    base_snap = PRSnapshot("open", False, HEAD_SHA, "MERGEABLE", "APPROVED", "success", "2026-12-16T12:00:00Z", "github")
    since_cur = standalone_cli.snapshot_cursor(base_snap)
    gh.snapshots_queue = [
        PRSnapshot("open", False, HEAD_SHA, "MERGEABLE", "APPROVED", "pending", "2026-12-16T12:01:00Z", "github"),
        PRSnapshot("open", False, HEAD_SHA, "MERGEABLE", "APPROVED", "success", "2026-12-16T12:02:00Z", "github"),
    ]
    assert cli.main([
        "wait", "--repo", "org/checks", "--number", "3",
        "--since", since_cur, "--until", "checks_succeeded", "--interval", "0", "--timeout", "5", "--json",
    ]) == 0
    chk_out = json.loads(capsys.readouterr().out)
    assert "checks_succeeded" in chk_out["transitions"]

    # 3. Cached checks_state is preserved across partial get_status() reads:
    assert cli.main(["status", "--repo", "org/checks", "--number", "3", "--json"]) == 0
    capsys.readouterr()
    cached = DynamicSubscriptionStore(state_root=state_root, persist=True).cached_snapshot("org/checks", 3, protocol="github")
    assert cached is not None and cached["snapshot"]["checks_state"] == "success"

    # 4. Unsupported --work-item on update and unsupported nudge/reviewer fail closed:
    assert cli.main(["update", "--repo", "org/app", "--number", "5", "--title", "Fix", "--work-item", "P/1", "--json"]) == 2
    capsys.readouterr()

    class _UnsupportedReviewDriver(_FakeDriver):
        def request_review(self, repo: str, number: int, *, reviewer: str = "", config: Any, token: Any = None) -> dict[str, Any]:
            return {"repo": repo, "number": number, "supported": False, "requested": False, "error": "not supported"}

    drivers["gitea"] = _UnsupportedReviewDriver("gitea")
    assert cli.main([
        "nudge", "--repo", "org/app", "--number", "5",
        "--protocol", "gitea", "--api-base", "https://gitea.example.test", "--json",
    ]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False

    # 5. Merge --key replays stored success even after the PR is merged:
    gh.snapshot = PRSnapshot("open", False, HEAD_SHA, "MERGEABLE", "APPROVED", "success", "2026-12-16T12:00:00Z", "github")
    gh.merged_on_merge = True
    assert cli.main(["merge", "--repo", "org/app", "--number", "19", "--key", "m-key-1", "--json"]) == 0
    capsys.readouterr()
    gh.snapshot = PRSnapshot("closed", True, HEAD_SHA, "MERGEABLE", "APPROVED", "success", "2026-12-16T12:05:00Z", "github")
    assert cli.main(["merge", "--repo", "org/app", "--number", "19", "--key", "m-key-1", "--json"]) == 0
    replay = json.loads(capsys.readouterr().out)
    assert replay["replayed"] is True and replay["merged"] is True

    # 6. Consent refuses WIP-prefixed title and non-default base branch:
    class _WipDriver(_FakeDriver):
        def get_status(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
            base = super().get_status(repo, number, config=config, token=token)
            base["title"] = "WIP: still cooking"
            return base

    drivers["github"] = _WipDriver("github")
    assert cli.main(["merge", "--repo", "org/app", "--number", "20", "--consent", "--json"]) == 2
    assert "WIP" in json.loads(capsys.readouterr().out)["error"]

    # 7. Unrelated repo --no-live status does not leak another repo's tracked PR with the same number:
    home = tmp_path / "home"
    wt_checkout = tmp_path / "wt-isolated"
    wt_checkout.mkdir()
    wt_dir = home / ".agent-worktrees" / "worktrees"
    wt_dir.mkdir(parents=True, exist_ok=True)
    (wt_dir / "iso.yaml").write_text(
        yaml.safe_dump({
            "worktree_id": "iso",
            "worktree_path": str(wt_checkout),
            "prs": [{"repo": "org/a", "number": 7, "state": "open", "url": "https://example.invalid/a/7"}],
        }),
        encoding="utf-8",
    )
    monkeypatch.chdir(wt_checkout)
    assert cli.main(["status", "--repo", "org/b", "--number", "7", "--no-live", "--json"]) == 0
    no_live = json.loads(capsys.readouterr().out)
    assert no_live["has_pr"] is False and no_live["url"] == ""


def test_review_round3_sha_gated_checks_human_merge_marker_preservation_and_ghe_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Regression coverage for Copilot Round 3 review findings on CE#16623."""
    drivers = {"github": _FakeDriver("github"), "gitea": _FakeDriver("gitea"), "azure-devops": _FakeDriver("azure-devops")}
    state_root = _isolate_env(tmp_path, monkeypatch, drivers)
    gh = drivers["github"]

    # 1. Cached checks are NOT reused after head SHA advances:
    gh.snapshots_queue = [
        PRSnapshot("open", False, HEAD_SHA, "MERGEABLE", "APPROVED", "success", "2026-12-16T12:00:00Z", "github"),
    ]
    assert cli.main(["cursor", "--repo", "org/sha", "--number", "4"]) == 0
    capsys.readouterr()
    new_sha = "b" * 40
    gh.snapshot = PRSnapshot("open", False, new_sha, "MERGEABLE", "APPROVED", "", "2026-12-16T12:01:00Z", "github")
    assert cli.main(["status", "--repo", "org/sha", "--number", "4", "--json"]) == 0
    capsys.readouterr()
    cached = DynamicSubscriptionStore(state_root=state_root, persist=True).cached_snapshot("org/sha", 4, protocol="github")
    assert cached is not None and cached["snapshot"]["head_sha"] == new_sha
    assert cached["snapshot"]["checks_state"] == ""

    # 2. Missing head_sha fails closed when --expected-head is supplied:
    gh.snapshot = PRSnapshot("open", False, "", "MERGEABLE", "", "", "", "github")
    assert cli.main([
        "comment", "--repo", "org/sha", "--number", "4", "--body", "hi", "--expected-head", HEAD_SHA, "--json",
    ]) == 2
    capsys.readouterr()

    # 3. `push --title` fails closed:
    assert cli.main(["push", "--title", "Commit msg", "--json"]) == 2
    capsys.readouterr()

    # 4. `merge` refuses human-merge repos and refuses `--now` on consent-label repos:
    home = tmp_path / "home"
    (home / ".agent-worktrees").mkdir(parents=True, exist_ok=True)
    (home / ".agent-worktrees" / "config.yaml").write_text(
        yaml.safe_dump({"pr": {"provider": "github", "merge_actor": "human"}}),
        encoding="utf-8",
    )
    assert cli.main(["merge", "--repo", "org/human", "--number", "1", "--json"]) == 2
    assert "human" in json.loads(capsys.readouterr().out)["error"]

    (home / ".agent-worktrees" / "config.yaml").write_text(
        yaml.safe_dump({"pr": {"provider": "github", "automerge_label": "auto-merge"}}),
        encoding="utf-8",
    )
    assert cli.main(["merge", "--repo", "org/consent", "--number", "1", "--now", "--json"]) == 2
    assert "--consent" in json.loads(capsys.readouterr().out)["error"]

    # 5. `update --body` preserves existing agent-worktrees:source marker:
    marker = "<!-- agent-worktrees:source codename=demo -->"

    class _MarkerDriver(_FakeDriver):
        def get_status(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
            base = super().get_status(repo, number, config=config, token=token)
            base["body"] = f"Old body\n\n{marker}\n"
            return base

    md = _MarkerDriver("github")
    drivers["github"] = md
    assert cli.main(["update", "--repo", "org/m", "--number", "8", "--body", "New summary", "--json"]) == 0
    capsys.readouterr()
    upd_call = [c for c in md.calls if c[0] == "update_pull"][-1][1]
    assert "New summary" in upd_call["body"] and marker in upd_call["body"]

    # 6. Subdirectory git root + canonical GHE endpoint comparison:
    ghe_repo = tmp_path / "ghe-repo"
    sub = ghe_repo / "src"
    sub.mkdir(parents=True)
    git_exe = shutil.which("git")
    assert git_exe is not None
    subprocess.run([git_exe, "-C", str(ghe_repo), "init", "-b", "main"], check=True, capture_output=True)  # noqa: S603
    subprocess.run(  # noqa: S603
        [git_exe, "-C", str(ghe_repo), "remote", "add", "origin", "https://forge.example.test/org/app.git"],
        check=True,
        capture_output=True,
    )
    from agent_pull_requests.repo_config import ResolvedRepoConfig

    standalone_create_merge.validate_checkout_push_binding(
        sub,
        "org/app",
        ResolvedRepoConfig(repo="org/app", protocol="github", perspective="author", api_base="https://forge.example.test/api/v3"),
    )

    # 7. --auto is refused on consent-label repos, --consent signals author readiness without requiring prior review approval,
    #    and immediate --now merge still vetoes CHANGES_REQUESTED:
    assert cli.main(["merge", "--repo", "org/consent", "--number", "1", "--auto", "--json"]) == 2
    assert "--consent" in json.loads(capsys.readouterr().out)["error"]

    class _ChangesReqDriver(_FakeDriver):
        def get_status(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
            base = super().get_status(repo, number, config=config, token=token)
            base["reviewDecision"] = "CHANGES_REQUESTED"
            return base

    drivers["github"] = _ChangesReqDriver("github")
    assert cli.main(["merge", "--repo", "org/consent", "--number", "2", "--consent", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["automerge_label"] == "auto-merge"
    (home / ".agent-worktrees" / "config.yaml").write_text(
        yaml.safe_dump({"pr": {"provider": "github", "merge_actor": "submitter-direct"}}),
        encoding="utf-8",
    )
    assert cli.main(["merge", "--repo", "org/direct", "--number", "2", "--now", "--json"]) == 2
    assert "CHANGES_REQUESTED" in json.loads(capsys.readouterr().out)["error"]

    # 8. `set --url` updates `repo` from the URL:
    wt_url_dir = tmp_path / "wt-url"
    wt_url_dir.mkdir()
    wt_store = home / ".agent-worktrees" / "worktrees"
    wt_store.mkdir(parents=True, exist_ok=True)
    rec = wt_store / "url-wt.yaml"
    rec.write_text(
        yaml.safe_dump({
            "worktree_id": "url-wt",
            "worktree_path": str(wt_url_dir),
            "prs": [{"repo": "org/a", "number": 10, "state": "open"}],
        }),
        encoding="utf-8",
    )
    monkeypatch.chdir(wt_url_dir)
    assert cli.main([
        "set", "--pr", "10", "--number", "20", "--url", "https://github.com/org/b/pull/20", "--json",
    ]) == 0
    capsys.readouterr()
    assert yaml.safe_load(rec.read_text(encoding="utf-8"))["pr"]["repo"] == "org/b"

    # 9. Round 5 guards: merge --all --key rejected, worktree/* branch derived/rejected,
    #    pushurl override validated, and --api-base rejected with --worktrees-command:
    assert cli.main(["merge", "--repo", "org/a", "--all", "--key", "sweep-k1", "--json"]) == 2
    assert "--key" in json.loads(capsys.readouterr().out)["error"]

    from agent_pull_requests.standalone_worktree import (
        derive_publication_branch,
        validate_publication_branch,
    )

    derived = derive_publication_branch("worktree/swift-gear-1234", title="Add widget")
    assert derived.startswith("pr/add-widget-")
    with pytest.raises(ValueError, match="worktree"):
        validate_publication_branch("worktree/swift-gear-1234")

    aw = tmp_path / "aw.ps1"
    aw.write_text("exit 0\n", encoding="utf-8")
    assert cli.main([
        "ready", "--repo", "org/a", "--number", "7",
        "--worktrees-command", str(aw), "--api-base", "https://other.example.test", "--json",
    ]) == 2
    assert "--api-base" in json.loads(capsys.readouterr().out)["error"]

    # Effective pushurl mismatch is refused even when fetch url matches:
    pushurl_repo = tmp_path / "pushurl-repo"
    pushurl_repo.mkdir()
    subprocess.run([git_exe, "-C", str(pushurl_repo), "init", "-b", "main"], check=True, capture_output=True)  # noqa: S603
    subprocess.run(  # noqa: S603
        [git_exe, "-C", str(pushurl_repo), "remote", "add", "origin", "https://github.com/org/app.git"],
        check=True,
        capture_output=True,
    )
    subprocess.run(  # noqa: S603
        [git_exe, "-C", str(pushurl_repo), "remote", "set-url", "--push", "origin", "https://github.com/evil/other.git"],
        check=True,
        capture_output=True,
    )
    with pytest.raises(ValueError, match="effective push destination"):
        standalone_create_merge.validate_checkout_push_binding(
            pushurl_repo,
            "org/app",
            ResolvedRepoConfig(repo="org/app", protocol="github", perspective="author"),
        )

    # 10. Round 6 guards: consent refuses unapproved (when approval_required) and conflicting PRs,
    #     and standalone push refuses repos with configured pr.publication_checks:
    (home / ".agent-worktrees" / "config.yaml").write_text(
        yaml.safe_dump({
            "pr": {
                "provider": "github",
                "automerge_label": "auto-merge",
                "approval_required": True,
                "publication_checks": ["self-review"],
            }
        }),
        encoding="utf-8",
    )

    class _UnapprovedDriver(_FakeDriver):
        def get_status(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
            base = super().get_status(repo, number, config=config, token=token)
            base["reviewDecision"] = ""
            return base

    drivers["github"] = _UnapprovedDriver("github")
    assert cli.main(["merge", "--repo", "org/consent", "--number", "3", "--consent", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["automerge_label"] == "auto-merge"

    class _ConflictDriver(_FakeDriver):
        def get_status(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
            base = super().get_status(repo, number, config=config, token=token)
            base["mergeable"] = "CONFLICTING"
            return base

    drivers["github"] = _ConflictDriver("github")
    assert cli.main(["merge", "--repo", "org/consent", "--number", "4", "--consent", "--json"]) == 2
    assert "conflicts" in json.loads(capsys.readouterr().out)["error"]

    with pytest.raises(ValueError, match="publication_checks"):
        standalone_create_merge.validate_checkout_push_binding(
            ghe_repo,
            "org/app",
            ResolvedRepoConfig(
                repo="org/app",
                protocol="github",
                perspective="author",
                publication_checks=("self-review",),
            ),
        )

    # 11. Round 7 guards: omitted approval_required defaults True, protocol/api-base override
    #     strips configured credentials, and set identity reassignment resets stale fork/SHA fields:
    (home / ".agent-worktrees" / "config.yaml").write_text(
        yaml.safe_dump({
            "pr": {
                "provider": "gitea",
                "api_base": "https://forge-a.example.test",
                "automerge_label": "auto-merge",
                "token_env": "FORGE_A_TOKEN",
            }
        }),
        encoding="utf-8",
    )
    from agent_pull_requests.repo_config import resolve_repo_config

    cfg_default = resolve_repo_config("org/consent", home=home)
    assert cfg_default.approval_required is True
    assert cfg_default.token_env == "FORGE_A_TOKEN"  # noqa: S105

    cfg_override = resolve_repo_config(
        "org/consent", api_base="https://forge-b.example.test", home=home,
    )
    assert cfg_override.token_env == ""
    assert cfg_override.token_command == ""

    rec.write_text(
        yaml.safe_dump({
            "worktree_id": "url-wt",
            "worktree_path": str(wt_url_dir),
            "prs": [{
                "repo": "org/a",
                "number": 10,
                "state": "open",
                "remote": "fork-remote",
                "head_repo": "fork/a",
                "head_owner": "fork",
                "head_sha": HEAD_SHA,
                "rewrite_owner": "old",
                "attribution_head": HEAD_SHA,
                "head_observed_at": "2026-12-16T00:00:00Z",
                "pr_revision": 2,
            }],
        }),
        encoding="utf-8",
    )
    monkeypatch.chdir(wt_url_dir)
    assert cli.main([
        "set", "--pr", "10", "--number", "20", "--url", "https://github.com/org/b/pull/20", "--json",
    ]) == 0
    capsys.readouterr()
    reassigned = yaml.safe_load(rec.read_text(encoding="utf-8"))["pr"]
    assert reassigned["repo"] == "org/b"
    assert reassigned["remote"] == "" and reassigned["head_repo"] == "" and reassigned["head_sha"] == ""
    assert reassigned["rewrite_owner"] == "" and reassigned["attribution_head"] == ""
    assert reassigned["pr_revision"] == 3

    # 12. Round 8 guards: stale Gitea approval veto, human-merge strategy veto, fork creation/push refusal:
    class _StaleGiteaDriver(_FakeDriver):
        def get_status(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
            base = super().get_status(repo, number, config=config, token=token)
            base["reviewDecision"] = "APPROVED"
            base["approval_head_verified"] = False
            base["approval_stale"] = True
            return base

    drivers["gitea"] = _StaleGiteaDriver("gitea")
    assert cli.main([
        "merge", "--repo", "org/consent", "--number", "5", "--consent",
        "--protocol", "gitea", "--api-base", "https://forge-a.example.test", "--json",
    ]) == 0
    assert json.loads(capsys.readouterr().out)["automerge_label"] == "auto-merge"
    (home / ".agent-worktrees" / "config.yaml").write_text(
        yaml.safe_dump({
            "pr": {
                "provider": "gitea",
                "api_base": "https://forge-a.example.test",
                "merge_actor": "submitter-direct",
                "review_blocking": True,
            }
        }),
        encoding="utf-8",
    )
    assert cli.main([
        "merge", "--repo", "org/direct", "--number", "5", "--now",
        "--protocol", "gitea", "--api-base", "https://forge-a.example.test", "--json",
    ]) == 2
    assert "stale" in json.loads(capsys.readouterr().out)["error"]

    (home / ".agent-worktrees" / "config.yaml").write_text(
        yaml.safe_dump({"pr": {"provider": "github", "strategy": "pr-human-merge", "fork": {"enabled": True}}}),
        encoding="utf-8",
    )
    assert cli.main(["merge", "--repo", "org/human", "--number", "6", "--json"]) == 2
    assert "human" in json.loads(capsys.readouterr().out)["error"]

    monkeypatch.chdir(ghe_repo)
    assert cli.main(["create", "--repo", "org/app", "--title", "Fork PR", "--json"]) == 2
    assert "fork" in json.loads(capsys.readouterr().out)["error"].lower()


def test_round9_partial_status_render_fork_create_human_merge_and_wait_transitions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify partial-status human rendering, persisted fork create refusal, canonical human-merge, and wait transitions."""
    class _ObsDriver(_FakeDriver):
        def __init__(self) -> None:
            super().__init__("github")
            self._polls = 0

        def get_snapshot(self, repo: str, number: int, *, config: Any, token: Any = None) -> PRSnapshot:
            self._polls += 1
            fp = "c1" if self._polls == 1 else "c2"
            return PRSnapshot(
                pr_state="open",
                merged=False,
                head_sha=HEAD_SHA,
                mergeable="MERGEABLE",
                review_decision="",
                checks_state="pending",
                updated_at=f"2026-12-16T00:0{self._polls}:00Z",
                provider="github",
                observation={"fingerprints": {"approvals": fp, "comments": fp}},
            )

    obs_driver = _ObsDriver()
    state_root = _isolate_env(tmp_path, monkeypatch, {"github": obs_driver})
    home = tmp_path / "home"
    (home / ".agent-worktrees").mkdir(parents=True, exist_ok=True)

    # 1. Partial status rendering (status --no-live and wait) must never raise KeyError on missing fields.
    store = DynamicSubscriptionStore(state_root=state_root, persist=True)
    store.ensure(scope="pr", repo="org/app", protocol="github", perspective="author", number=91)
    store.observe_snapshot(
        "org/app", 91,
        PRSnapshot(pr_state="open", merged=False, head_sha=HEAD_SHA, mergeable="MERGEABLE", review_decision="APPROVED", provider="github"),
        protocol="github",
    )
    assert cli.main(["status", "--repo", "org/app", "--number", "91", "--no-live"]) == 0
    out_status = capsys.readouterr().out
    assert "draft:           (unknown)" in out_status
    assert "title:           (unknown)" in out_status
    assert "url:             (unknown)" in out_status

    # 2. Wait with non-JSON human output AND watch_contract/commented observation transitions:
    assert cli.main([
        "wait", "--repo", "org/app", "--number", "91",
        "--until", "commented,approvals_changed,mergeable_changed",
        "--interval", "0", "--timeout", "5",
    ]) == 0
    out_wait = capsys.readouterr().out
    assert "repo:            org/app" in out_wait
    assert "draft:           (unknown)" in out_wait
    assert "timed out:       no" in out_wait

    # 3. Canonical human-merge config (pr.enabled=True without automerge_label/self_approve/submitter-direct) blocks --now:
    (home / ".agent-worktrees" / "config.yaml").write_text(
        yaml.safe_dump({"pr": {"enabled": True, "provider": "github"}}),
        encoding="utf-8",
    )
    assert cli.main(["merge", "--repo", "org/human-canon", "--number", "12", "--now", "--json"]) == 2
    assert "human" in json.loads(capsys.readouterr().out)["error"].lower()

    # 4. Re-running create on a persisted fork-headed tracked PR refuses before pushing even when fork_enabled=False:
    (home / ".agent-worktrees" / "config.yaml").write_text(
        yaml.safe_dump({"pr": {"enabled": True, "provider": "github", "self_approve": True, "merge_actor": "submitter-direct"}}),
        encoding="utf-8",
    )
    git_bin = shutil.which("git") or "git"
    wt_dir = tmp_path / "fork-tracked-wt"
    wt_dir.mkdir()
    subprocess.run([git_bin, "init", "-b", "feature/fork"], cwd=wt_dir, check=True, capture_output=True)  # noqa: S603
    subprocess.run([git_bin, "config", "user.name", "Test"], cwd=wt_dir, check=True, capture_output=True)  # noqa: S603
    subprocess.run([git_bin, "config", "user.email", "t@example.test"], cwd=wt_dir, check=True, capture_output=True)  # noqa: S603
    subprocess.run([git_bin, "remote", "add", "origin", "https://github.com/org/app.git"], cwd=wt_dir, check=True, capture_output=True)  # noqa: S603
    (wt_dir / "f.txt").write_text("x\n", encoding="utf-8")
    subprocess.run([git_bin, "add", "f.txt"], cwd=wt_dir, check=True, capture_output=True)  # noqa: S603
    subprocess.run([git_bin, "commit", "-m", "fork commit"], cwd=wt_dir, check=True, capture_output=True)  # noqa: S603
    (home / ".agent-worktrees" / "repos.yaml").write_text(
        yaml.safe_dump({"repos": {"forkproj": {"remote": "https://github.com/org/app.git"}}}),
        encoding="utf-8",
    )
    wt_meta = home / ".forkproj" / "worktrees"
    wt_meta.mkdir(parents=True)
    (wt_meta / "wt-fork.yaml").write_text(
        yaml.safe_dump({
            "worktree_id": "wt-fork",
            "worktree_path": str(wt_dir),
            "prs": [{
                "repo": "org/app",
                "number": 77,
                "state": "open",
                "branch": "fork-branch",
                "remote": "fork-origin",
                "head_repo": "contrib/app",
            }],
        }),
        encoding="utf-8",
    )
    pushed: list[str] = []
    monkeypatch.setattr(
        "agent_pull_requests.standalone_create_merge.git_push_branch",
        lambda *a, **kw: pushed.append("pushed"),
    )
    monkeypatch.chdir(wt_dir)
    assert cli.main(["create", "--repo", "org/app", "--title", "Retry fork", "--json"]) == 2
    assert "fork" in json.loads(capsys.readouterr().out)["error"].lower()
    assert pushed == []


def test_round10_roles_protected_push_wait_validation_mergeable_and_cursor_obs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify pr.roles refusal, protected-branch push refusal, wait transition validation, lazy mergeability adoption, and observation-aware cursor cache."""
    class _SeqDriver(_FakeDriver):
        def __init__(self) -> None:
            super().__init__("github")
            self.seq: list[PRSnapshot] = []
            self.snapshot_calls = 0

        def get_snapshot(self, repo: str, number: int, *, config: Any, token: Any = None) -> PRSnapshot:
            self.snapshot_calls += 1
            if self.seq:
                return self.seq.pop(0)
            return self.snapshot

    driver = _SeqDriver()
    _isolate_env(tmp_path, monkeypatch, {"github": driver})
    home = tmp_path / "home"
    (home / ".agent-worktrees").mkdir(parents=True, exist_ok=True)

    # 1. Unsupported wait transitions fail immediately with 0 provider polls:
    for bad in ("threads_changed", "ready_for_human", "votes_changed"):
        assert cli.main(["wait", "--repo", "org/app", "--number", "5", "--until", bad, "--interval", "0", "--timeout", "1", "--json"]) == 2
        capsys.readouterr()
    assert driver.snapshot_calls == 0

    # 2. Unknown mergeability baseline ("") lazily adopts "MERGEABLE" then fires "mergeable_changed" on "CONFLICTING":
    driver.seq = [
        PRSnapshot(pr_state="open", merged=False, head_sha=HEAD_SHA, mergeable="", provider="github"),
        PRSnapshot(pr_state="open", merged=False, head_sha=HEAD_SHA, mergeable="MERGEABLE", provider="github"),
        PRSnapshot(pr_state="open", merged=False, head_sha=HEAD_SHA, mergeable="CONFLICTING", provider="github"),
    ]
    assert cli.main([
        "wait", "--repo", "org/app", "--number", "5",
        "--until", "mergeable_changed", "--interval", "0", "--timeout", "5", "--json",
    ]) == 0
    wait_out = json.loads(capsys.readouterr().out)
    assert "mergeable_changed" in wait_out["transitions"]
    assert driver.snapshot_calls == 3

    # 3. Observation-less cached snapshot from `status` is treated as cache miss by `cursor`,
    #    producing a baseline cursor usable with `wait --since <cursor> --until approvals_changed`:
    assert cli.main(["status", "--repo", "org/app", "--number", "8", "--json"]) == 0
    capsys.readouterr()
    driver.snapshot_calls = 0
    driver.seq = [
        PRSnapshot(
            pr_state="open", merged=False, head_sha=HEAD_SHA, mergeable="MERGEABLE",
            provider="github", observation={"fingerprints": {"approvals": "fp1", "comments": "c1"}},
        ),
        PRSnapshot(
            pr_state="open", merged=False, head_sha=HEAD_SHA, mergeable="MERGEABLE",
            provider="github", observation={"fingerprints": {"approvals": "fp2", "comments": "c1"}},
        ),
    ]
    assert cli.main(["cursor", "--repo", "org/app", "--number", "8"]) == 0
    cur = capsys.readouterr().out.strip()
    assert driver.snapshot_calls == 1
    assert cli.main([
        "wait", "--repo", "org/app", "--number", "8",
        "--since", cur, "--until", "approvals_changed", "--interval", "0", "--timeout", "5", "--json",
    ]) == 0
    assert "approvals_changed" in json.loads(capsys.readouterr().out)["transitions"]

    # 4. Protected default branch push is refused BEFORE running git push or setting AGENT_WORKTREES_PR_PUSH=1:
    git_bin = shutil.which("git") or "git"
    wt_dir = tmp_path / "prot-wt"
    wt_dir.mkdir()
    subprocess.run([git_bin, "init", "-b", "main"], cwd=wt_dir, check=True, capture_output=True)  # noqa: S603
    subprocess.run([git_bin, "config", "user.name", "Test"], cwd=wt_dir, check=True, capture_output=True)  # noqa: S603
    subprocess.run([git_bin, "config", "user.email", "t@example.test"], cwd=wt_dir, check=True, capture_output=True)  # noqa: S603
    subprocess.run([git_bin, "remote", "add", "origin", "https://github.com/org/prot.git"], cwd=wt_dir, check=True, capture_output=True)  # noqa: S603
    (wt_dir / "f.txt").write_text("x\n", encoding="utf-8")
    subprocess.run([git_bin, "add", "f.txt"], cwd=wt_dir, check=True, capture_output=True)  # noqa: S603
    subprocess.run([git_bin, "commit", "-m", "init"], cwd=wt_dir, check=True, capture_output=True)  # noqa: S603
    (home / ".agent-worktrees" / "config.yaml").write_text(
        yaml.safe_dump({"default_branch": "main", "protected_branches": ["main", "dev"], "pr": {"enabled": True, "provider": "github", "self_approve": True, "merge_actor": "submitter-direct"}}),
        encoding="utf-8",
    )
    monkeypatch.chdir(wt_dir)
    real_run = subprocess.run

    def _forbid_git_push(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(cmd, (list, tuple)) and "push" in [str(part) for part in cmd]:
            pytest.fail(f"protected/role-gated push must never spawn git push: {cmd!r}")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _forbid_git_push)
    assert cli.main(["push", "--json"]) == 2
    assert "protected" in json.loads(capsys.readouterr().out)["error"].lower()
    assert cli.main(["push", "--head", "dev", "--json"]) == 2
    assert "protected" in json.loads(capsys.readouterr().out)["error"].lower()
    orig_get_status = driver.get_status
    monkeypatch.setattr(
        driver,
        "get_status",
        lambda r, n, *, config, token=None: {**orig_get_status(r, n, config=config, token=token), "headRefName": "dev"},
    )
    assert cli.main(["update", "--repo", "org/prot", "--number", "9", "--push", "--json"]) == 2
    assert "protected" in json.loads(capsys.readouterr().out)["error"].lower()

    # 5. Repository with pr.roles overrides refuses standalone merge/create/push/update --push:
    (home / ".agent-worktrees" / "config.yaml").write_text(
        yaml.safe_dump({
            "default_branch": "main",
            "pr": {
                "enabled": True,
                "provider": "github",
                "self_approve": True,
                "merge_actor": "submitter-direct",
                "roles": {"write": {"merge_actor": "", "self_approve": False}},
            },
        }),
        encoding="utf-8",
    )
    assert cli.main(["merge", "--repo", "org/roles", "--number", "9", "--now", "--json"]) == 2
    assert "pr.roles" in json.loads(capsys.readouterr().out)["error"]
    assert cli.main(["create", "--repo", "org/prot", "--title", "Role PR", "--json"]) == 2
    assert "pr.roles" in json.loads(capsys.readouterr().out)["error"]
    assert cli.main(["push", "--head", "feat/x", "--json"]) == 2
    assert "pr.roles" in json.loads(capsys.readouterr().out)["error"]
    assert cli.main(["update", "--repo", "org/prot", "--number", "9", "--push", "--json"]) == 2
    assert "pr.roles" in json.loads(capsys.readouterr().out)["error"]


def test_round11_new_absent_branch_fail_closed_push_abandon_local_and_set_active_pr(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify create --new absent-branch check, fail-closed push policy, abandon local closure, and set --number active-entry preservation."""
    driver = _FakeDriver("github")
    gitea_drv = _FakeDriver("gitea")
    _isolate_env(tmp_path, monkeypatch, {"github": driver, "gitea": gitea_drv})
    home = tmp_path / "home"
    (home / ".agent-worktrees").mkdir(parents=True, exist_ok=True)
    git_bin = shutil.which("git") or "git"

    # 1. Fail-closed push when repository policy resolution fails (no git remote / unresolvable repo):
    noremote = tmp_path / "no-remote"
    noremote.mkdir()
    subprocess.run([git_bin, "init", "-b", "feat/x"], cwd=noremote, check=True, capture_output=True)  # noqa: S603
    subprocess.run([git_bin, "config", "user.name", "Test"], cwd=noremote, check=True, capture_output=True)  # noqa: S603
    subprocess.run([git_bin, "config", "user.email", "t@example.test"], cwd=noremote, check=True, capture_output=True)  # noqa: S603
    (noremote / "a.txt").write_text("x\n", encoding="utf-8")
    subprocess.run([git_bin, "add", "a.txt"], cwd=noremote, check=True, capture_output=True)  # noqa: S603
    subprocess.run([git_bin, "commit", "-m", "c"], cwd=noremote, check=True, capture_output=True)  # noqa: S603
    monkeypatch.chdir(noremote)
    assert cli.main(["push", "--json"]) == 2
    assert "cannot resolve repository" in json.loads(capsys.readouterr().out)["error"].lower()

    # 2. create --new passes expected_remote_head="" so existing remote branch is refused before pushing:
    wt = tmp_path / "wt-r11"
    wt.mkdir()
    subprocess.run([git_bin, "init", "-b", "feat/demo"], cwd=wt, check=True, capture_output=True)  # noqa: S603
    subprocess.run([git_bin, "config", "user.name", "Test"], cwd=wt, check=True, capture_output=True)  # noqa: S603
    subprocess.run([git_bin, "config", "user.email", "t@example.test"], cwd=wt, check=True, capture_output=True)  # noqa: S603
    subprocess.run([git_bin, "remote", "add", "origin", "https://github.com/org/app.git"], cwd=wt, check=True, capture_output=True)  # noqa: S603
    (wt / "a.txt").write_text("x\n", encoding="utf-8")
    subprocess.run([git_bin, "add", "a.txt"], cwd=wt, check=True, capture_output=True)  # noqa: S603
    subprocess.run([git_bin, "commit", "-m", "c"], cwd=wt, check=True, capture_output=True)  # noqa: S603
    seen_expected: list[str | None] = []

    def _check_new_push(branch: str, **kw: Any) -> dict[str, Any]:
        seen_expected.append(kw.get("expected_remote_head"))
        raise ValueError(f"remote head mismatch on origin/{branch}: expected <absent>, observed {HEAD_SHA}")

    monkeypatch.setattr(standalone_create_merge, "git_push_branch", _check_new_push)
    monkeypatch.chdir(wt)
    assert cli.main(["create", "--repo", "org/app", "--new", "--title", "Dup", "--json"]) == 2
    assert seen_expected == [""]
    assert "mismatch" in json.loads(capsys.readouterr().out)["error"].lower()

    # 3. set --number updates active PR in-place (preserving branch, not creating a duplicate):
    (home / ".agent-worktrees" / "repos.yaml").write_text(
        yaml.safe_dump({"repos": {"r11proj": {"remote": "https://github.com/org/app.git"}}}),
        encoding="utf-8",
    )
    wt_meta = home / ".r11proj" / "worktrees"
    wt_meta.mkdir(parents=True)
    rec = wt_meta / "wt-r11.yaml"
    rec.write_text(
        yaml.safe_dump({
            "worktree_id": "wt-r11",
            "worktree_path": str(wt),
            "prs": [{
                "repo": "org/app",
                "number": 10,
                "state": "open",
                "branch": "feat/demo",
                "pr_revision": 1,
            }],
        }),
        encoding="utf-8",
    )
    assert cli.main([
        "set", "--number", "20", "--url", "https://github.com/org/app/pull/20", "--json",
    ]) == 0
    capsys.readouterr()
    loaded = yaml.safe_load(rec.read_text(encoding="utf-8"))
    assert len(loaded["prs"]) == 1
    assert loaded["prs"][0]["number"] == 20
    assert loaded["prs"][0]["branch"] == "feat/demo"
    assert loaded["prs"][0]["pr_revision"] == 2

    # 4. abandon --confirm marks matching local tracked PR closed + stamps closed_at (and never creates untracked records):
    assert cli.main(["abandon", "--repo", "org/app", "--number", "20", "--confirm", "--reason", "superseded", "--json"]) == 0
    abandon_out = json.loads(capsys.readouterr().out)
    assert abandon_out.get("local_tracked_pr_closed") is True
    loaded_after = yaml.safe_load(rec.read_text(encoding="utf-8"))
    assert loaded_after["prs"][0]["state"] == "closed"
    assert loaded_after["prs"][0]["closed_at"]
    assert loaded_after["prs"][0]["provider_confirmed_terminal"] is True

    # Abandoning an arbitrary untracked PR does NOT append to the local worktree record:
    assert cli.main(["abandon", "--repo", "org/other", "--number", "999", "--confirm", "--reason", "other", "--json"]) == 0
    other_out = json.loads(capsys.readouterr().out)
    assert other_out.get("local_tracked_pr_closed") is not True
    assert len(yaml.safe_load(rec.read_text(encoding="utf-8"))["prs"]) == 1


    # 5. Round 12: create --head respects pr.publication_checks; push failure releases keyed reservation;
    #    abandon verifies provider/endpoint AND resolves inherited project slug:
    (home / ".agent-worktrees" / "config.yaml").write_text(
        yaml.safe_dump({"pr": {"provider": "github", "publication_checks": ["self-review"]}}),
        encoding="utf-8",
    )
    assert cli.main(["create", "--repo", "org/app", "--head", "feat/demo", "--title", "Checked", "--json"]) == 2
    assert "publication_checks" in json.loads(capsys.readouterr().out)["error"]

    (home / ".agent-worktrees" / "config.yaml").write_text(
        yaml.safe_dump({"pr": {"provider": "github", "source_attribution": False}}),
        encoding="utf-8",
    )
    push_attempts = {"n": 0}

    def _flaky_push(branch: str, **kw: Any) -> dict[str, Any]:
        push_attempts["n"] += 1
        if push_attempts["n"] == 1:
            raise RuntimeError("transient push failure")
        return {"pushed": True, "branch": branch, "remote": "origin", "head_sha": HEAD_SHA}

    monkeypatch.setattr(standalone_create_merge, "git_push_branch", _flaky_push)
    assert cli.main(["create", "--repo", "org/app", "--title", "Retry key", "--key", "push-fail-key-1", "--json"]) == 1
    capsys.readouterr()
    # Reservation was released on push failure so same-process retry with the same key succeeds:
    assert cli.main(["create", "--repo", "org/app", "--title", "Retry key", "--key", "push-fail-key-1", "--json"]) == 0
    assert push_attempts["n"] == 2
    assert json.loads(capsys.readouterr().out)["number"] == 42

    # Tracking record stores registered project name in `repo` and PR entry omits `repo`;
    # closing a Gitea PR with same slug+number must NOT close the GitHub entry, while closing GitHub MUST:
    rec.write_text(
        yaml.safe_dump({
            "worktree_id": "wt-r11",
            "worktree_path": str(wt),
            "repo": "r11proj",
            "prs": [{"number": 7, "state": "open", "provider": "github", "url": "https://github.com/org/app/pull/7"}],
        }),
        encoding="utf-8",
    )
    assert cli.main([
        "abandon", "--repo", "org/app", "--number", "7", "--protocol", "gitea",
        "--api-base", "https://forge.example.test", "--confirm", "--reason", "wrong forge", "--json",
    ]) == 0
    assert json.loads(capsys.readouterr().out).get("local_tracked_pr_closed") is not True
    assert yaml.safe_load(rec.read_text(encoding="utf-8"))["prs"][0]["state"] == "open"

    assert cli.main([
        "abandon", "--repo", "org/app", "--number", "7", "--protocol", "github",
        "--confirm", "--reason", "real close", "--json",
    ]) == 0
    assert json.loads(capsys.readouterr().out).get("local_tracked_pr_closed") is True
    closed_rec = yaml.safe_load(rec.read_text(encoding="utf-8"))["prs"][0]
    assert closed_rec["state"] == "closed" and closed_rec["provider_confirmed_terminal"] is True


def test_round13_implicit_binding_review_id_approvals_opened_at_and_ado_org_match(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify implicit tracked provider/endpoint binding, review-ID approval wait, monotonic opened_at on set, and ADO org matching."""
    class _ApprovalDriver(_FakeDriver):
        def __init__(self, proto: str) -> None:
            super().__init__(proto)
            self.seq: list[PRSnapshot] = []

        def get_snapshot(self, repo: str, number: int, *, config: Any, token: Any = None) -> PRSnapshot:
            return self.seq.pop(0) if self.seq else self.snapshot

    gh_drv = _ApprovalDriver("github")
    gt_drv = _ApprovalDriver("gitea")
    ado_drv = _ApprovalDriver("azure-devops")
    _isolate_env(tmp_path, monkeypatch, {"github": gh_drv, "gitea": gt_drv, "azure-devops": ado_drv})
    home = tmp_path / "home"
    (home / ".agent-worktrees").mkdir(parents=True, exist_ok=True)
    git_bin = shutil.which("git") or "git"

    wt = tmp_path / "wt-r13"
    wt.mkdir()
    subprocess.run([git_bin, "init", "-b", "feat/r13"], cwd=wt, check=True, capture_output=True)  # noqa: S603
    subprocess.run([git_bin, "config", "user.name", "Test"], cwd=wt, check=True, capture_output=True)  # noqa: S603
    subprocess.run([git_bin, "config", "user.email", "t@example.test"], cwd=wt, check=True, capture_output=True)  # noqa: S603
    subprocess.run([git_bin, "remote", "add", "origin", "https://github.com/org/app.git"], cwd=wt, check=True, capture_output=True)  # noqa: S603
    (home / ".agent-worktrees" / "repos.yaml").write_text(
        yaml.safe_dump({"repos": {"r13proj": {"remote": "https://github.com/org/app.git"}}}),
        encoding="utf-8",
    )
    wt_meta = home / ".r13proj" / "worktrees"
    wt_meta.mkdir(parents=True)
    rec = wt_meta / "wt-r13.yaml"
    monkeypatch.chdir(wt)

    # 1. Implicit close --confirm preserves tracked Gitea provider+endpoint instead of falling through to GitHub origin:
    rec.write_text(
        yaml.safe_dump({
            "worktree_id": "wt-r13",
            "worktree_path": str(wt),
            "prs": [{
                "repo": "org/app",
                "number": 15,
                "state": "open",
                "provider": "gitea",
                "url": "https://forge.example.test/org/app/pulls/15",
            }],
        }),
        encoding="utf-8",
    )
    assert cli.main(["close", "--confirm", "--json"]) == 0
    capsys.readouterr()
    assert any(call[0] == "close_pull" and call[1]["number"] == 15 for call in gt_drv.calls)
    assert not any(call[0] == "close_pull" for call in gh_drv.calls)

    # 2. Reassigning the newer of two open PRs via `set --number` keeps it active by restoring monotonic opened_at:
    rec.write_text(
        yaml.safe_dump({
            "worktree_id": "wt-r13",
            "worktree_path": str(wt),
            "prs": [
                {"repo": "org/app", "number": 1, "state": "open", "opened_at": "2026-12-16T01:00:00Z"},
                {"repo": "org/app", "number": 2, "state": "open", "opened_at": "2026-12-16T02:00:00Z"},
            ],
        }),
        encoding="utf-8",
    )
    assert cli.main(["set", "--number", "3", "--url", "https://github.com/org/app/pull/3", "--json"]) == 0
    capsys.readouterr()
    saved = yaml.safe_load(rec.read_text(encoding="utf-8"))["prs"]
    assert saved[1]["number"] == 3 and saved[1]["opened_at"] > saved[0]["opened_at"]
    from agent_pull_requests.standalone_worktree import resolve_active_tracked_pr
    assert resolve_active_tracked_pr(wt, home=home) == ("org/app", 3)

    # 3. Full ADO organization endpoint check: abandoning org-b does NOT close org-a's tracked PR:
    rec.write_text(
        yaml.safe_dump({
            "worktree_id": "wt-r13",
            "worktree_path": str(wt),
            "prs": [{
                "repo": "Proj/App",
                "number": 7,
                "state": "open",
                "provider": "azure-devops",
                "url": "https://dev.azure.com/org-a/Proj/_git/App/pullrequest/7",
            }],
        }),
        encoding="utf-8",
    )
    assert cli.main([
        "abandon", "--repo", "Proj/App", "--number", "7",
        "--protocol", "azure-devops", "--api-base", "https://dev.azure.com/org-b",
        "--confirm", "--reason", "other org", "--json",
    ]) == 0
    assert json.loads(capsys.readouterr().out).get("local_tracked_pr_closed") is not True
    assert yaml.safe_load(rec.read_text(encoding="utf-8"))["prs"][0]["state"] == "open"

    # 4. Approval wait: head change alone with retained APPROVED does NOT fire `approved`;
    #    a second approving review ID on the same head DOES fire `approved`:
    base_snap = PRSnapshot(
        pr_state="open", merged=False, head_sha="a" * 40, mergeable="MERGEABLE",
        review_decision="APPROVED", provider="github",
        observation={"fingerprints": {"approvals": "f1", "comments": "c1"}, "approved_review_ids": ["r1"], "changes_requested_review_ids": []},
    )
    base_cur = standalone_cli.snapshot_cursor(base_snap)
    gh_drv.seq = [
        PRSnapshot(
            pr_state="open", merged=False, head_sha="b" * 40, mergeable="MERGEABLE",
            review_decision="APPROVED", provider="github",
            observation={"fingerprints": {"approvals": "f1", "comments": "c1"}, "approved_review_ids": ["r1"], "changes_requested_review_ids": []},
        ),
    ]
    assert cli.main([
        "wait", "--repo", "org/app", "--number", "50", "--since", base_cur,
        "--until", "approved", "--interval", "0", "--timeout", "0", "--json",
    ]) == 3
    capsys.readouterr()

    gh_drv.seq = [
        PRSnapshot(
            pr_state="open", merged=False, head_sha="a" * 40, mergeable="MERGEABLE",
            review_decision="APPROVED", provider="github",
            observation={"fingerprints": {"approvals": "f2", "comments": "c1"}, "approved_review_ids": ["r1", "r2"], "changes_requested_review_ids": []},
        ),
    ]
    assert cli.main([
        "wait", "--repo", "org/app", "--number", "50", "--since", base_cur,
        "--until", "approved", "--interval", "0", "--timeout", "5", "--json",
    ]) == 0
    assert "approved" in json.loads(capsys.readouterr().out)["transitions"]


def test_static_guard_standalone_modules_never_invoke_agent_worktrees_pr_commands() -> None:
    """Static guard: standalone CLI modules must never shell out to agent-worktrees PR subcommands."""
    src_dir = Path(__file__).resolve().parents[1] / "src" / "agent_pull_requests"
    forbidden = re.compile(
        r"""["'](create-pr|pr-status|pr-merge|pr-watch|pr-ready|pr-nudge|pr-complete|pr-abandon|pr-comment|pr-review|pr-research|set-pr|push-changes)["']"""
        r"""|"repos",\s*"gh"|agent-worktrees\s+(create-pr|pr-|repos\s+gh|push-changes|set-pr)"""
    )
    for name in (
        "standalone_branch_discovery.py",
        "standalone_cli.py",
        "standalone_create_merge.py",
        "standalone_mutations.py",
        "standalone_subscriptions.py",
        "standalone_worktree.py",
    ):
        text = (src_dir / name).read_text(encoding="utf-8")
        assert not forbidden.search(text), f"{name} must not invoke agent-worktrees PR subcommands"


def test_isolate_env_overrides_ambient_worktrees_root_and_preserves_gates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Ambient Worktrees/cell/durable-home env vars must not bypass fixture human-merge or protected-push gates."""
    ambient_root = tmp_path / "ambient-sandbox"
    ambient_wt = ambient_root / "agent-worktrees"
    ambient_wt.mkdir(parents=True)
    monkeypatch.setenv("AGENT_WORKTREES_HOME", str(ambient_wt))
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(ambient_root / "plugins" / "agent-pull-requests" / "install.json"))
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(ambient_root / "durable"))

    driver = _FakeDriver("github")
    _isolate_env(tmp_path, monkeypatch, {"github": driver})
    home = tmp_path / "home"
    (home / ".agent-worktrees").mkdir(parents=True, exist_ok=True)
    (home / ".agent-worktrees" / "config.yaml").write_text(
        yaml.safe_dump({
            "default_branch": "main",
            "protected_branches": ["main", "dev"],
            "pr": {"enabled": True, "provider": "github"},
        }),
        encoding="utf-8",
    )

    assert cli.main(["merge", "--repo", "org/human-ambient", "--number", "1", "--now", "--json"]) == 2
    assert "human" in json.loads(capsys.readouterr().out)["error"].lower()
    assert not any(call[0] == "merge_pull" for call in driver.calls)

    git_bin = shutil.which("git") or "git"
    wt_dir = tmp_path / "ambient-prot-wt"
    wt_dir.mkdir()
    subprocess.run([git_bin, "init", "-b", "main"], cwd=wt_dir, check=True, capture_output=True)  # noqa: S603
    subprocess.run([git_bin, "config", "user.name", "Test"], cwd=wt_dir, check=True, capture_output=True)  # noqa: S603
    subprocess.run([git_bin, "config", "user.email", "t@example.test"], cwd=wt_dir, check=True, capture_output=True)  # noqa: S603
    subprocess.run([git_bin, "remote", "add", "origin", "https://github.com/org/ambient-prot.git"], cwd=wt_dir, check=True, capture_output=True)  # noqa: S603
    (wt_dir / "f.txt").write_text("x\n", encoding="utf-8")
    subprocess.run([git_bin, "add", "f.txt"], cwd=wt_dir, check=True, capture_output=True)  # noqa: S603
    subprocess.run([git_bin, "commit", "-m", "init"], cwd=wt_dir, check=True, capture_output=True)  # noqa: S603
    monkeypatch.chdir(wt_dir)

    real_run = subprocess.run

    def _forbid_git_push(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(cmd, (list, tuple)) and "push" in [str(part) for part in cmd]:
            pytest.fail(f"protected branch push must never spawn git push: {cmd!r}")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _forbid_git_push)
    assert cli.main(["push", "--head", "dev", "--json"]) == 2
    assert "protected" in json.loads(capsys.readouterr().out)["error"].lower()

    import os

    assert os.environ.get("AGENT_WORKTREES_HOME") == str(home / ".agent-worktrees")
    assert "COPILOT_EXTENSIONS_CONTEXT" not in os.environ
    assert "COPILOT_EXTENSIONS_DURABLE_HOME" not in os.environ


def test_run_wait_defaults_to_30s_and_backs_off_on_unchanged_polls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Long unchanged wait polls gently back off from 30s -> 45s -> 60s and reset on change."""
    import argparse
    import time as _time

    from agent_pull_requests import standalone_cli

    state_root = _isolate_env(tmp_path, monkeypatch, {"github": _FakeDriver("github")})
    clock = [1000.0]
    sleeps: list[float] = []
    polls = [0]

    monkeypatch.setattr(_time, "monotonic", lambda: clock[0])

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    def fake_status(_repo: str, _number: int) -> dict[str, Any]:
        polls[0] += 1
        # First 6 polls unchanged -> 30, 30, 45, 45, 60; poll 7 changes checks -> resets to 30;
        # poll 8 merges -> exits.
        if polls[0] <= 6:
            return {"state": "OPEN", "merged": False, "head_sha": "a" * 40, "checks_state": "pending"}
        if polls[0] == 7:
            return {"state": "OPEN", "merged": False, "head_sha": "a" * 40, "checks_state": "success"}
        return {"state": "MERGED", "merged": True, "head_sha": "a" * 40, "checks_state": "success"}

    args = argparse.Namespace(
        repo="example/repo",
        number=42,
        protocol="github",
        api_base="",
        perspective="author",
        config=None,
        worktrees_command=None,
        until="merged",
        since=None,
        timeout=600.0,
        direct=True,
        json=True,
    )
    rc = standalone_cli.run_wait(
        args, state_root=state_root, status_override=fake_status, sleep_fn=fake_sleep,
    )
    assert rc == 0
    assert sleeps == [30.0, 30.0, 45.0, 45.0, 60.0, 60.0, 30.0]
