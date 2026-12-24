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
        "create", "--worktrees-command", str(aw), "--title", "Fix ping @alice", "--body", "cc @bob",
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
    assert cli.main(["--project", "my-proj", "status", "--worktrees-command", str(aw), "--json"]) == 0
    assert seen[0][:4] == [str(aw), "--project", "my-proj", "pr-status"]
    capsys.readouterr()

    monkeypatch.setenv(worktree_author.PROJECT_ENV, "env-proj")
    assert cli.main(["status", "--worktrees-command", str(aw), "--all", "--format", "jsonl"]) == 0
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
    rc = cli.main([
        "wait", "--worktrees-command", str(aw), "--until", "approved,merged",
        "--since", "cur-1", "--timeout", "5", "--json",
    ])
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
                    {"name": "unit-tests", "source": "check_run", "state": "failure", "url": ""},
                ],
            }),
            stderr="",
        )

    monkeypatch.setattr(worktree_author, "run_command", fake_run)
    rc = cli.main(["checks", "--worktrees-command", str(aw), "--format", "jsonl"])
    assert rc == 0
    assert seen[1][1:] == ["pr-watch", "snapshot", "org/gitea-repo", "77", "--json"]
    row = json.loads(capsys.readouterr().out.strip())
    assert row["name"] == "unit-tests"
    assert row["kind"] == "check_run"
    assert row["conclusion"] == "failure"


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
    assert cli.main(["merge", "--worktrees-command", str(aw), "--now", "--json"]) == 0
    assert seen[-1][1:] == ["pr-merge", "org/app", "88", "--now", "--json"]
    capsys.readouterr()

    assert cli.main(["merge", "--worktrees-command", str(aw), "--consent", "--dry-run", "--json"]) == 0
    assert seen[-1][1:] == ["pr-merge", "org/app", "88", "--dry-run", "--json"]
    capsys.readouterr()

    assert cli.main(["merge", "--worktrees-command", str(aw), "--all", "--json"]) == 0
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
    assert cli.main(["push", "--worktrees-command", str(aw), "--json"]) == 0
    assert seen[-1][1:] == ["push-changes", "--json"]

    assert cli.main(["update", "--worktrees-command", str(aw), "--push", "--json"]) == 0
    assert seen[-1][1:] == ["push-changes", "--json"]

    assert cli.main(["ready", "--worktrees-command", str(aw), "--json"]) == 0
    assert seen[-1][1:] == ["pr-ready", "--json"]

    assert cli.main(["nudge", "--worktrees-command", str(aw), "--json"]) == 0
    assert seen[-1][1:] == ["pr-nudge", "--json"]

    assert cli.main(["complete", "--worktrees-command", str(aw), "--dry-run", "--json"]) == 0
    assert seen[-1][1:] == ["pr-complete", "--dry-run", "--json"]

    assert cli.main(["abandon", "--worktrees-command", str(aw), "--reason", "superseded", "--confirm", "--json"]) == 0
    assert seen[-1][1:] == ["pr-abandon", "--reason", "superseded", "--confirm", "--json"]

    assert cli.main(["cursor", "--worktrees-command", str(aw)]) == 0
    assert seen[-1][1:] == ["pr-watch", "cursor", "org/app", "55"]

    assert cli.main(["diff", "--worktrees-command", str(aw), "--json"]) == 0
    assert seen[-1][1:] == ["pr-watch", "diff", "org/app", "55", "--json"]

    assert cli.main(["threads", "--worktrees-command", str(aw), "--json"]) == 0
    assert seen[-1][1:] == ["pr-watch", "threads", "org/app", "55", "--json"]

    assert cli.main(["comment", "--worktrees-command", str(aw), "--body", "hi @reviewer", "--json"]) == 0
    assert seen[-1][1:3] == ["pr-comment", "hi `@reviewer`"]

    assert cli.main(["review", "--worktrees-command", str(aw), "--approve", "--body", "lgtm @author", "--json"]) == 0
    assert seen[-1][1:5] == ["pr-review", "--approve", "--body", "lgtm `@author`"]

    assert cli.main([
        "review", "--worktrees-command", str(aw), "--approve",
        "--expected-head", "a" * 40, "--body", "lgtm", "--json",
    ]) == 0
    assert seen[-1][1:] == [
        "pr-review", "--approve", "--expected-head", "a" * 40, "--body", "lgtm", "--json",
    ]

    # Mixed-version compatibility: an older agent-worktrees runtime rejecting
    # --expected-head must fail closed with update guidance without retrying
    # without the guard.
    mixed_calls: list[list[str]] = []

    def older_aw_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        mixed_calls.append(argv)
        return subprocess.CompletedProcess(
            argv, 2, stdout="", stderr="agent-worktrees pr-review: error: unrecognized arguments: --expected-head",
        )

    monkeypatch.setattr(worktree_author, "run_command", older_aw_run)
    capsys.readouterr()
    assert cli.main([
        "review", "--worktrees-command", str(aw), "--approve",
        "--expected-head", "b" * 40, "--json",
    ]) == 2
    assert len(mixed_calls) == 1
    mixed_err = json.loads(capsys.readouterr().out)["error"]
    assert "update agent-worktrees" in mixed_err
    assert "refusing to drop" in mixed_err
    monkeypatch.setattr(worktree_author, "run_command", fake_run)

    assert cli.main(["research", "--worktrees-command", str(aw), "--repo", "org/app", "--json"]) == 0
    assert seen[-1][1:] == ["pr-research", "org/app", "--json"]

    assert cli.main(["set", "--worktrees-command", str(aw), "--url", "https://example.invalid/1", "--number", "1", "--json"]) == 0
    assert seen[-1][1:] == ["set-pr", "--url", "https://example.invalid/1", "--number", "1", "--json"]

    assert cli.main(["bar", "--worktrees-command", str(aw), "--json"]) == 0
    assert seen[-1][1:] == ["pr", "bar", "--json"]

    assert cli.main(["rounds", "--worktrees-command", str(aw), "--json"]) == 0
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

    rc = cli.main(["update", "--worktrees-command", str(aw), "--title", "Updated title", "--json"])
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
    assert cli.main(["create-pr", "--worktrees-command", str(aw), "--title", "Hello", "--json"]) == 0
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
    monkeypatch.setattr(worktree_author, "_is_windows", lambda: True)
    args = cli.build_parser().parse_args(["status"])
    prefix = worktree_author.resolve_worktrees_prefix(args, command_resolver=lambda: str(cmd_shim))
    assert prefix == [str(ps1_shim)]


@pytest.mark.parametrize(
    "argv",
    [
        ["comment", "--body", "hi", "--dry-run", "--json"],
        ["review", "--approve", "--dry-run", "--json"],
        ["ready", "--dry-run", "--json"],
        ["nudge", "--dry-run", "--json"],
    ],
)
def test_worktree_fallback_dry_run_never_dispatches_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    aw = _fake_aw(tmp_path)
    monkeypatch.setenv(worktree_author.WORKTREES_COMMAND_ENV, str(aw))
    monkeypatch.setattr(worktree_author, "run_command", lambda *_a, **_k: pytest.fail("must not mutate"))
    rc = cli.main([argv[0], "--worktrees-command", str(aw), *argv[1:]])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True


def test_inferred_pr_number_refuses_explicit_mismatched_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)
    monkeypatch.setenv(worktree_author.WORKTREES_COMMAND_ENV, str(aw))

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[1] == "pr-status":
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps({"has_pr": True, "repo": "org/a", "number": 55}),
                stderr="",
            )
        pytest.fail("must refuse mismatched repo before dispatching mutation/read")

    monkeypatch.setattr(worktree_author, "run_command", fake_run)
    rc = cli.main(["merge", "--worktrees-command", str(aw), "--repo", "org/b", "--now", "--json"])
    assert rc == 2
    assert "org/a" in json.loads(capsys.readouterr().out)["error"]


@pytest.mark.parametrize(
    "argv",
    [
        ["create", "--title", "x", "--base", "main", "--json"],
        ["create", "--title", "x", "--key", "op-1", "--json"],
        ["create", "--title", "x", "--source-workspace", "/ws", "--expected-head", "a" * 40, "--json"],
        ["merge", "--now", "--rebase", "--json"],
        ["merge", "--now", "--auto", "--json"],
        ["merge", "--now", "--delete-branch", "--json"],
        ["merge", "--now", "--key", "op-1", "--json"],
        ["push", "--repo", "org/other", "--json"],
        ["push", "--expected-remote-head", "a" * 40, "--json"],
        ["comment", "--repo", "org/other", "--number", "7", "--body", "hi", "--json"],
        ["review", "--repo", "org/other", "--number", "7", "--approve", "--json"],
        ["nudge", "--repo", "org/other", "--json"],
    ],
)
def test_worktree_mode_refuses_unsupported_or_dropped_protections(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    aw = _fake_aw(tmp_path)
    monkeypatch.setenv(worktree_author.WORKTREES_COMMAND_ENV, str(aw))
    monkeypatch.setattr(worktree_author, "run_command", lambda *_a, **_k: pytest.fail("must refuse"))
    rc = cli.main([argv[0], "--worktrees-command", str(aw), *argv[1:]])
    assert rc == 2
    assert "error" in json.loads(capsys.readouterr().out)


def test_worktree_handlers_propagate_owned_cleanup_error_and_retain_temp_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_procutil.owned_process import OwnedCleanupError

    aw = _fake_aw(tmp_path)
    monkeypatch.setenv(worktree_author.WORKTREES_COMMAND_ENV, str(aw))
    body_file = tmp_path / "body.md"
    body_file.write_text("ping @alice\n", encoding="utf-8")
    captured_body_paths: list[Path] = []

    def fail_cleanup(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "--body-file" in argv:
            captured_body_paths.append(Path(argv[argv.index("--body-file") + 1]))
        raise OwnedCleanupError(None)

    monkeypatch.setattr(worktree_author, "run_command", fail_cleanup)
    with pytest.raises(OwnedCleanupError):
        cli.main(["create", "--worktrees-command", str(aw), "--title", "Fix", "--body-file", str(body_file), "--json"])
    assert len(captured_body_paths) == 1
    assert captured_body_paths[0].exists()
    captured_body_paths[0].unlink(missing_ok=True)


def test_custom_worktrees_command_supports_implicit_target_and_sweep_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)
    seen: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        if argv[1] == "pr-status":
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps({"has_pr": True, "repo": "org/app", "number": 44}),
                stderr="",
            )
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"ok": True}), stderr="")

    monkeypatch.setattr(worktree_author, "run_command", fake_run)
    assert cli.main(["merge", "--worktrees-command", str(aw), "--now", "--json"]) == 0
    assert seen[-1] == [str(aw), "pr-merge", "org/app", "44", "--now", "--json"]
    capsys.readouterr()

    assert cli.main(["merge", "--all", "--worktrees-command", str(aw), "--json"]) == 0
    assert seen[-1] == [str(aw), "pr-merge", "--all", "--json"]


def test_project_flag_rewrites_legacy_alias_and_pr_watch_translates_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)
    monkeypatch.setenv(worktree_author.WORKTREES_COMMAND_ENV, str(aw))
    seen: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"ok": True}), stderr="")

    monkeypatch.setattr(worktree_author, "run_command", fake_run)
    assert cli.main(["--project", "demo", "create-pr", "--worktrees-command", str(aw), "--title", "Hi", "--json"]) == 0
    assert seen[-1][:4] == [str(aw), "--project", "demo", "create-pr"]
    assert "[CLI-RELEARN]" in capsys.readouterr().err

    assert cli.main([
        "pr-watch", "wait", "org/repo", "42", "--worktrees-command", str(aw),
        "--until", "merged", "--timeout", "5", "--json",
    ]) == 0
    assert seen[-1][1:] == [
        "pr-watch", "wait", "org/repo", "42", "--until", "merged", "--interval", "15.0", "--timeout", "5.0", "--json",
    ]
    capsys.readouterr()

    assert cli.main(["pr-watch", "cursor", "org/repo", "42", "--worktrees-command", str(aw)]) == 0
    assert seen[-1][1:] == ["pr-watch", "cursor", "org/repo", "42"]


def test_update_push_with_empty_body_emits_one_combined_json_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)
    monkeypatch.setenv(worktree_author.WORKTREES_COMMAND_ENV, str(aw))
    seen: list[list[str]] = []

    def fake_wt_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        if argv[1] == "push-changes":
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"pushed": True}), stderr="")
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
                "actions": {"description": {"status": "confirmed", "changed": True}},
            }),
            stderr="",
        )

    monkeypatch.setattr(worktree_author, "run_command", fake_wt_run)
    monkeypatch.setattr(native_author, "run_command", fake_native_run)
    monkeypatch.setattr(native_cli, "run_command", fake_native_run)

    rc = cli.main(["update", "--worktrees-command", str(aw), "--push", "--body", "", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["push"] == {"pushed": True}
    assert any(cmd[1] == "pr-update" for cmd in seen)


def test_complete_partial_guarded_args_refuses_cleanly_and_passthrough_accepts_leading_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)
    monkeypatch.setenv(worktree_author.WORKTREES_COMMAND_ENV, str(aw))
    rc = cli.main(["complete", "--worktrees-command", str(aw), "--repo", "org/repo", "--json"])
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "not-attempted"
    assert "expected-branch" in payload["error"]

    seen: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"ok": True}), stderr="")

    monkeypatch.setattr(worktree_author, "run_command", fake_run)
    assert cli.main(["rounds", "--worktrees-command", str(aw), "--max-rounds", "3", "--json"]) == 0
    assert seen[-1][1:] == ["pr", "rounds", "--max-rounds", "3", "--json"]

    assert cli.main(["bar", "--worktrees-command", str(aw), "--", "--reviewer", "someone"]) == 0
    assert seen[-1][1:] == ["pr", "bar", "--reviewer", "someone"]


def test_round3_create_no_open_with_head_config_refusal_ready_abandon_mismatch_and_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_aw(tmp_path)
    monkeypatch.setenv(worktree_author.WORKTREES_COMMAND_ENV, str(aw))
    monkeypatch.setattr(cli, "_github_create", lambda *_a, **_k: pytest.fail("must not open PR"))
    assert cli.main([
        "create", "--repo", "org/app", "--head", "feat", "--title", "Fix", "--no-open", "--json",
    ]) == 2
    assert "--no-open" in json.loads(capsys.readouterr().out)["error"]

    def fake_active_a(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[1] == "pr-status":
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps({"has_pr": True, "repo": "org/a", "number": 55}),
                stderr="",
            )
        pytest.fail(f"must not mutate mismatched repo: {argv}")

    monkeypatch.setattr(worktree_author, "run_command", fake_active_a)
    assert cli.main(["ready", "--worktrees-command", str(aw), "--repo", "org/b", "--json"]) == 2
    assert "org/a" in json.loads(capsys.readouterr().out)["error"]
    assert cli.main(["abandon", "--worktrees-command", str(aw), "--repo", "org/b", "--reason", "dup", "--confirm", "--json"]) == 2
    assert "org/a" in json.loads(capsys.readouterr().out)["error"]

    monkeypatch.setattr(worktree_author, "run_command", lambda *_a, **_k: pytest.fail("must refuse --config"))
    assert cli.main(["comment", "--worktrees-command", str(aw), "--body", "hi", "--config", "policy.yaml", "--json"]) == 2
    assert "--config" in json.loads(capsys.readouterr().out)["error"]
    assert cli.main(["ready", "--worktrees-command", str(aw), "--config", "policy.yaml", "--json"]) == 2
    assert "--config" in json.loads(capsys.readouterr().out)["error"]

    seen: list[list[str]] = []

    def fake_ok(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"ok": True}), stderr="")

    monkeypatch.setattr(worktree_author, "run_command", fake_ok)
    assert cli.main(["pr-comment", "hello", "--worktrees-command", str(aw), "--json"]) == 0
    assert seen[-1][1:3] == ["pr-comment", "hello"]
    capsys.readouterr()

    assert cli.main(["pr-research", "org/app", "--worktrees-command", str(aw), "--json"]) == 0
    assert seen[-1][1:] == ["pr-research", "org/app", "--json"]
    capsys.readouterr()

    monkeypatch.setattr(worktree_author, "run_command", lambda *_a, **_k: pytest.fail("must refuse"))
    assert cli.main(["update", "--worktrees-command", str(aw), "--push", "--number", "7", "--json"]) == 2
    assert "--number" in json.loads(capsys.readouterr().out)["error"]
    assert cli.main(["abandon", "--worktrees-command", str(aw), "--creation", "", "--reason", "dup", "--confirm", "--json"]) == 2
    assert "--creation" in json.loads(capsys.readouterr().out)["error"]
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["abandon", "--worktrees-command", str(aw), "--number", "7", "--creation", "abc", "--reason", "dup", "--confirm"])
    assert exc_info.value.code == 2
