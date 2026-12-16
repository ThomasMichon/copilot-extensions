"""Tests for worktree-aware PR authorship verbs and automatic Worktrees peer resolution."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import __main__ as cli
from agent_pull_requests import native_author, native_cli, worktree_author


def _fake_aw(tmp_path: Path, name: str | None = None) -> Path:
    filename = name or ("aw.ps1" if os.name == "nt" else "aw")
    path = tmp_path / filename
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    return path


def test_worktree_create_delegates_to_create_pr_with_mention_sanitization_and_peer_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)
    monkeypatch.setenv(worktree_author.WORKTREES_COMMAND_ENV, str(aw))
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(
            argv, 0,
            stdout=json.dumps({
                "pr_opened": True, "repo": "owner/app", "number": 42,
                "url": "https://example.invalid/owner/app/pulls/42",
            }),
            stderr="",
        )

    monkeypatch.setattr(worktree_author, "run_command", fake_run)
    rc = cli.main([
        "create", "--title", "Fix ping @alice", "--body", "cc @bob",
        "--draft", "--topic", "auth", "--json",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["number"] == 42
    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert argv[0] == str(aw)
    assert argv[1] == "create-pr"
    assert "`@alice`" in argv[argv.index("--title") + 1]
    assert "`@bob`" in argv[argv.index("--body") + 1]
    assert "--draft" in argv
    assert "--topic" in argv and argv[argv.index("--topic") + 1] == "auth"
    assert kwargs["env"][worktree_author.INTERNAL_PR_PEER_ENV] == "1"


def test_project_flag_and_env_inject_project_into_worktrees_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)
    monkeypatch.setenv(worktree_author.WORKTREES_COMMAND_ENV, str(aw))
    seen: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        return subprocess.CompletedProcess(
            argv, 0,
            stdout=json.dumps({"has_pr": True, "repo": "org/repo", "number": 9}),
            stderr="",
        )

    monkeypatch.setattr(worktree_author, "run_command", fake_run)
    assert cli.main(["--project", "my-proj", "status", "--json"]) == 0
    assert seen[0][:4] == [str(aw), "--project", "my-proj", "pr-status"]
    capsys.readouterr()

    monkeypatch.setenv(worktree_author.PROJECT_ENV, "env-proj")
    assert cli.main(["status", "--all", "--format", "jsonl"]) == 0
    assert seen[1][:4] == [str(aw), "--project", "env-proj", "pr-status"]
    assert "--all" in seen[1]
    assert json.loads(capsys.readouterr().out.strip())["number"] == 9


def test_worktree_wait_resolves_active_pr_and_forwards_until_and_since(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)
    monkeypatch.setenv(worktree_author.WORKTREES_COMMAND_ENV, str(aw))
    seen: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        if argv[1] == "pr-status":
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps({"has_pr": True, "repo": "org/repo", "number": 123}),
                stderr="",
            )
        return subprocess.CompletedProcess(
            argv, 124,
            stdout=json.dumps({"repo": "org/repo", "pr": 123, "timed_out": True}),
            stderr="",
        )

    monkeypatch.setattr(worktree_author, "run_command", fake_run)
    rc = cli.main(["wait", "--until", "approved,merged", "--since", "cur-1", "--timeout", "5", "--json"])
    assert rc == 124
    assert seen[0][1:] == ["pr-status", "--no-live", "--json"]
    assert seen[1][1:] == [
        "pr-watch", "wait", "org/repo", "123",
        "--until", "approved,merged", "--since", "cur-1",
        "--interval", "15.0", "--timeout", "5.0", "--json",
    ]
    assert json.loads(capsys.readouterr().out)["timed_out"] is True


def test_worktree_checks_reads_provider_neutral_snapshot_for_active_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)
    monkeypatch.setenv(worktree_author.WORKTREES_COMMAND_ENV, str(aw))
    seen: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        if argv[1] == "pr-status":
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps({"has_pr": True, "repo": "org/gitea-repo", "number": 77}),
                stderr="",
            )
        return subprocess.CompletedProcess(
            argv, 0,
            stdout=json.dumps({
                "repo": "org/gitea-repo",
                "pr": 77,
                "head_sha": "abc123",
                "checks_state": "failure",
                "check_failures": [
                    {"name": "unit-tests", "kind": "check_run", "status": "COMPLETED", "conclusion": "FAILURE"},
                ],
            }),
            stderr="",
        )

    monkeypatch.setattr(worktree_author, "run_command", fake_run)
    rc = cli.main(["checks", "--format", "jsonl"])
    assert rc == 0
    assert seen[1][1:] == ["pr-watch", "snapshot", "org/gitea-repo", "77", "--json"]
    row = json.loads(capsys.readouterr().out.strip())
    assert row["name"] == "unit-tests"
    assert row["conclusion"] == "FAILURE"


def test_worktree_merge_supports_now_consent_all_and_active_pr_inference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)
    monkeypatch.setenv(worktree_author.WORKTREES_COMMAND_ENV, str(aw))
    seen: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        if argv[1] == "pr-status":
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps({"has_pr": True, "repo": "org/app", "number": 88}),
                stderr="",
            )
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"merged": True}), stderr="")

    monkeypatch.setattr(worktree_author, "run_command", fake_run)
    assert cli.main(["merge", "--now", "--json"]) == 0
    assert seen[-1][1:] == ["pr-merge", "org/app", "88", "--now", "--json"]
    capsys.readouterr()

    assert cli.main(["merge", "--consent", "--dry-run", "--json"]) == 0
    assert seen[-1][1:] == ["pr-merge", "org/app", "88", "--dry-run", "--json"]
    capsys.readouterr()

    assert cli.main(["merge", "--all", "--json"]) == 0
    assert seen[-1][1:] == ["pr-merge", "--all", "--json"]


def test_worktree_push_update_ready_nudge_complete_abandon_and_simple_verbs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)
    monkeypatch.setenv(worktree_author.WORKTREES_COMMAND_ENV, str(aw))
    seen: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        if argv[1] == "pr-status":
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps({"has_pr": True, "repo": "org/app", "number": 55}),
                stderr="",
            )
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"ok": True}), stderr="")

    monkeypatch.setattr(worktree_author, "run_command", fake_run)
    assert cli.main(["push", "--json"]) == 0
    assert seen[-1][1:] == ["push-changes", "--json"]

    assert cli.main(["update", "--push", "--json"]) == 0
    assert seen[-1][1:] == ["push-changes", "--json"]

    assert cli.main(["ready", "--json"]) == 0
    assert seen[-1][1:] == ["pr-ready", "--json"]

    assert cli.main(["nudge", "--json"]) == 0
    assert seen[-1][1:] == ["pr-nudge", "--json"]

    assert cli.main(["complete", "--dry-run", "--json"]) == 0
    assert seen[-1][1:] == ["pr-complete", "--dry-run", "--json"]

    assert cli.main(["abandon", "--reason", "superseded", "--confirm", "--json"]) == 0
    assert seen[-1][1:] == ["pr-abandon", "--reason", "superseded", "--confirm", "--json"]

    assert cli.main(["cursor"]) == 0
    assert seen[-1][1:] == ["pr-watch", "cursor", "org/app", "55"]

    assert cli.main(["diff", "--json"]) == 0
    assert seen[-1][1:] == ["pr-watch", "diff", "org/app", "55", "--json"]

    assert cli.main(["threads", "--json"]) == 0
    assert seen[-1][1:] == ["pr-watch", "threads", "org/app", "55", "--json"]

    assert cli.main(["comment", "--body", "hi @reviewer", "--json"]) == 0
    assert seen[-1][1:3] == ["pr-comment", "hi `@reviewer`"]

    assert cli.main(["review", "--approve", "--body", "lgtm @author", "--json"]) == 0
    assert seen[-1][1:5] == ["pr-review", "--approve", "--body", "lgtm `@author`"]

    assert cli.main(["research", "--repo", "org/app", "--json"]) == 0
    assert seen[-1][1:] == ["pr-research", "org/app", "--json"]

    assert cli.main(["set", "--url", "https://example.invalid/1", "--number", "1", "--json"]) == 0
    assert seen[-1][1:] == ["set-pr", "--url", "https://example.invalid/1", "--number", "1", "--json"]

    assert cli.main(["bar", "--json"]) == 0
    assert seen[-1][1:] == ["pr", "bar", "--json"]

    assert cli.main(["rounds", "--json"]) == 0
    assert seen[-1][1:] == ["pr", "rounds", "--json"]
    capsys.readouterr()


def test_update_auto_resolves_worktrees_command_and_active_pr_for_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)
    monkeypatch.setenv(worktree_author.WORKTREES_COMMAND_ENV, str(aw))
    seen: list[list[str]] = []

    def fake_wt_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        return subprocess.CompletedProcess(
            argv, 0,
            stdout=json.dumps({"has_pr": True, "repo": "org/app", "number": 91}),
            stderr="",
        )

    def fake_native_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        if argv[1] == "pr-author-capabilities":
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps({
                    "schema": "agent-worktrees.pr-author-capabilities", "version": 1,
                    "repo": "org/app", "provider": "github",
                    "operations": {"metadata-update": True},
                }),
                stderr="",
            )
        return subprocess.CompletedProcess(
            argv, 0,
            stdout=json.dumps({
                "schema": "agent-worktrees.pr-metadata", "version": 1,
                "repo": "org/app", "number": 91, "provider": "github",
                "publication_retained": True, "ok": True,
                "actions": {"title": {"status": "confirmed", "changed": True}},
            }),
            stderr="",
        )

    monkeypatch.setattr(worktree_author, "run_command", fake_wt_run)
    monkeypatch.setattr(native_author, "run_command", fake_native_run)
    monkeypatch.setattr(native_cli, "run_command", fake_native_run)

    rc = cli.main(["update", "--title", "Updated title", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert any(cmd[1] == "pr-update" and "--number=91" in cmd for cmd in seen)


def test_migration_map_forwards_create_pr_and_pr_watch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)
    monkeypatch.setenv(worktree_author.WORKTREES_COMMAND_ENV, str(aw))
    seen: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"ok": True}), stderr="")

    monkeypatch.setattr(worktree_author, "run_command", fake_run)
    assert cli.main(["create-pr", "--title", "Hello", "--json"]) == 0
    assert seen[-1][1] == "create-pr"
    err = capsys.readouterr().err
    assert "[CLI-RELEARN]" in err


def test_prefer_powershell_sibling_on_windows_auto_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cmd_shim = tmp_path / "agent-worktrees.cmd"
    ps1_shim = tmp_path / "agent-worktrees.ps1"
    cmd_shim.write_text("@echo off\n", encoding="utf-8")
    ps1_shim.write_text("exit 0\n", encoding="utf-8")
    monkeypatch.delenv(worktree_author.WORKTREES_COMMAND_ENV, raising=False)
    monkeypatch.setattr(os, "name", "nt")
    args = cli.build_parser().parse_args(["status"])
    prefix = worktree_author.resolve_worktrees_prefix(args, command_resolver=lambda: str(cmd_shim))
    assert prefix == [str(ps1_shim)]
