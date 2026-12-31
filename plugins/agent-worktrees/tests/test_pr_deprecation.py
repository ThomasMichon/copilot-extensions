"""Tests for legacy ``agent-worktrees`` PR command deprecation notices."""

from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_worktrees import __main__ as m
from agent_worktrees import config as cfg
from agent_worktrees import pr_deprecation, tracking


@pytest.mark.parametrize(
    ("argv", "expected_old", "expected_new"),
    [
        (["create-pr", "--json"], "create-pr", "create"),
        (["pr-create", "--json"], "pr-create", "create"),
        (["pr-status", "--json"], "pr-status", "status"),
        (["pr-merge", "42", "--now"], "pr-merge", "merge"),
        (["pr-ready", "--json"], "pr-ready", "ready"),
        (["pr-complete", "--json"], "pr-complete", "complete"),
        (["pr-nudge", "--json"], "pr-nudge", "nudge"),
        (["pr-abandon", "--reason", "superseded"], "pr-abandon", "abandon"),
        (["pr-diff", "--json"], "pr-diff", "diff"),
        (["pr-comment", "hello"], "pr-comment", "comment"),
        (["pr-review", "--approve"], "pr-review", "review"),
        (["pr-research", "owner/repo"], "pr-research", "research"),
        (["set-pr", "--number", "7"], "set-pr", "set"),
        (["pr-watch", "wait", "owner/repo", "7"], "pr-watch wait", "wait"),
        (["pr-watch", "cursor", "owner/repo", "7"], "pr-watch cursor", "cursor"),
        (["pr-watch", "status", "owner/repo", "7"], "pr-watch status", "status"),
        (["pr-watch", "threads", "owner/repo", "7"], "pr-watch threads", "threads"),
        (["pr-watch", "diff", "owner/repo", "7"], "pr-watch diff", "diff"),
        (["pr", "create", "--json"], "pr create", "create"),
        (["pr", "status", "--json"], "pr status", "status"),
        (["pr", "watch", "wait", "owner/repo", "7"], "pr watch wait", "wait"),
        (["pr", "watch", "cursor", "owner/repo", "7"], "pr watch cursor", "cursor"),
        (["pr", "watch", "status", "owner/repo", "7"], "pr watch status", "status"),
        (["pr", "watch", "threads", "owner/repo", "7"], "pr watch threads", "threads"),
        (["pr", "watch", "diff", "owner/repo", "7"], "pr watch diff", "diff"),
        (["pr", "merge", "7", "--now"], "pr merge", "merge"),
        (["pr", "complete", "--json"], "pr complete", "complete"),
        (["pr", "ready", "--json"], "pr ready", "ready"),
        (["pr", "research", "owner/repo"], "pr research", "research"),
        (["pr", "bar"], "pr bar", "bar"),
        (["pr", "rounds"], "pr rounds", "rounds"),
    ],
)
def test_resolve_deprecated_pr_command_matches_author_verbs(
    argv: list[str], expected_old: str, expected_new: str,
) -> None:
    assert pr_deprecation.resolve_deprecated_pr_command(argv) == (expected_old, expected_new)


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["list", "--json"],
        ["finalize", "--json"],
        ["push-changes", "--json"],
        ["pr-sweep", "owner/repo", "--fleet", "--json"],
        ["pr-publication-labels", "--json"],
        ["pr-author-ready", "--json"],
        ["pr-author-comment", "--json"],
        ["pr-author-review", "--json"],
        ["pr-author-close", "--json"],
        ["pr-author-nudge", "--json"],
        ["pr-thread-resolve", "--json"],
        ["pr-thread-reopen", "--json"],
        ["pr-watch", "snapshot", "owner/repo", "7", "--json"],
        ["pr-watch", "snapshot-batch", "--json"],
        ["pr-watch", "population", "--contract", "--json"],
        ["pr-watch", "inventory", "--json"],
        ["pr-watch", "checks", "owner/repo", "lenses"],
        ["pr-watch", "reply", "owner/repo", "7"],
        ["pr-watch", "requeue", "owner/repo", "7"],
        ["pr-watch", "subscribe", "owner/repo", "7"],
        ["pr-watch", "stop", "--notify", "me"],
        ["pr-watch", "ownerstatus", "--json"],
        ["pr-watch", "16266", "--json"],
        ["pr", "watch"],
        ["pr", "watch", "snapshot", "owner/repo", "7", "--json"],
        ["pr", "watch", "population", "--contract", "--json"],
        ["pr", "watch", "inventory", "--json"],
        ["create-pr", "--help"],
        ["pr-status", "-h"],
        ["pr", "--help"],
    ],
)
def test_resolve_deprecated_pr_command_skips_internal_and_non_pr_verbs(argv: list[str]) -> None:
    assert pr_deprecation.resolve_deprecated_pr_command(argv) is None


@pytest.mark.parametrize(
    "env",
    [
        {pr_deprecation.INTERNAL_PR_PEER_ENV: "1"},
        {pr_deprecation.INTERNAL_PR_PEER_ENV: "true"},
        {pr_deprecation.QUIET_DEPRECATION_ENV: "1"},
        {pr_deprecation.QUIET_DEPRECATION_ENV: "yes"},
    ],
)
def test_maybe_warn_suppressed_for_internal_peer_and_quiet_override(env: dict[str, str]) -> None:
    buf = io.StringIO()
    assert pr_deprecation.maybe_warn(["pr-status", "--json"], environ=env, stream=buf) is False
    assert buf.getvalue() == ""


def test_main_emits_deprecation_on_stderr_without_corrupting_json_stdout(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv(pr_deprecation.INTERNAL_PR_PEER_ENV, raising=False)
    monkeypatch.delenv(pr_deprecation.QUIET_DEPRECATION_ENV, raising=False)
    monkeypatch.setattr(m, "_resolve_active_project", lambda _p: ("demo", Path("/demo")))
    monkeypatch.setattr(m, "_cwd_is_inside_project", lambda _a: True)

    def _fake_lazy(verb: str, argv: list[str]) -> int:
        assert verb == "pr-status"
        print(json.dumps({"has_pr": True, "number": 42}))
        return 0

    monkeypatch.setattr(m, "_dispatch_lazy", _fake_lazy)

    rc = m.main(["pr-status", "--json"])
    assert rc == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"has_pr": True, "number": 42}
    assert "[DEPRECATED] 'agent-worktrees pr-status' is deprecated" in captured.err
    assert "agent-pull-requests status" in captured.err
    assert "<repo> pull-requests status" in captured.err

    # When called as an internal peer from agent-pull-requests, stderr stays clean.
    monkeypatch.setenv(pr_deprecation.INTERNAL_PR_PEER_ENV, "1")
    rc_peer = m.main(["pr-status", "--json"])
    assert rc_peer == 0
    captured_peer = capsys.readouterr()
    assert json.loads(captured_peer.out) == {"has_pr": True, "number": 42}
    assert captured_peer.err == ""


def test_push_changes_pr_mode_deprecation_only_fires_in_pr_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    direct_cfg = SimpleNamespace(
        repo_name="demo",
        default_repo=SimpleNamespace(pr=SimpleNamespace(enabled=False, required=False)),
    )
    buf = io.StringIO()
    assert pr_deprecation.maybe_warn_push_changes_pr_mode(
        direct_cfg, "wt-1", environ={}, stream=buf,
    ) is False
    assert buf.getvalue() == ""

    required_pr_cfg = SimpleNamespace(
        repo_name="demo",
        default_repo=SimpleNamespace(pr=SimpleNamespace(enabled=True, required=True)),
    )
    assert pr_deprecation.maybe_warn_push_changes_pr_mode(
        required_pr_cfg, "wt-1", environ={}, stream=buf,
    ) is True
    assert "'agent-worktrees push-changes' is deprecated" in buf.getvalue()
    assert "agent-pull-requests push" in buf.getvalue()

    # Optional PR repo with no tracked PR branch stays silent.
    optional_pr_cfg = SimpleNamespace(
        repo_name="demo",
        default_repo=SimpleNamespace(pr=SimpleNamespace(enabled=True, required=False)),
    )
    monkeypatch.setattr(cfg, "tracking_dir", lambda _repo=None: tmp_path)
    buf_opt = io.StringIO()
    assert pr_deprecation.maybe_warn_push_changes_pr_mode(
        optional_pr_cfg, "wt-2", environ={}, stream=buf_opt,
    ) is False
    assert buf_opt.getvalue() == ""

    # Optional PR repo WITH an active tracked PR branch emits the notice.
    (tmp_path / "wt-2.yaml").write_text("worktree_id: wt-2\n", encoding="utf-8")
    monkeypatch.setattr(
        tracking, "load_record",
        lambda _p: SimpleNamespace(pr=SimpleNamespace(branch="pr/wt-2")),
    )
    assert pr_deprecation.maybe_warn_push_changes_pr_mode(
        optional_pr_cfg, "wt-2", environ={}, stream=buf_opt,
    ) is True
    assert "agent-pull-requests push" in buf_opt.getvalue()

    # Internal peer suppression still applies.
    buf_peer = io.StringIO()
    assert pr_deprecation.maybe_warn_push_changes_pr_mode(
        required_pr_cfg, "wt-1",
        environ={pr_deprecation.INTERNAL_PR_PEER_ENV: "1"},
        stream=buf_peer,
    ) is False
    assert buf_peer.getvalue() == ""


def test_help_text_marks_deprecated_pr_commands() -> None:
    help_text = m.build_parser().format_help()
    assert "[Deprecated: use agent-pull-requests create]" in help_text
    assert "[Deprecated: use agent-pull-requests status]" in help_text
    assert "[Deprecated: use agent-pull-requests merge]" in help_text
    assert "[Deprecated: use agent-pull-requests wait]" in help_text


@pytest.mark.parametrize(
    ("subverb", "expect_warning"),
    [
        ("status", True),
        ("threads", True),
        ("diff", True),
        ("snapshot", False),
    ],
)
def test_fast_read_entry_emits_deprecation_only_for_author_subverbs(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    subverb: str,
    expect_warning: bool,
) -> None:
    from agent_worktrees import current_roster_entry, pr_cli

    monkeypatch.delenv(pr_deprecation.INTERNAL_PR_PEER_ENV, raising=False)
    monkeypatch.delenv(pr_deprecation.QUIET_DEPRECATION_ENV, raising=False)

    def _fake_watch(argv: list[str]) -> int:
        print(json.dumps({"subverb": argv[0], "pr": 7}))
        return 0

    monkeypatch.setattr(pr_cli, "cmd_pr_watch_dispatch", _fake_watch)

    runner = current_roster_entry.select_read(["pr-watch", subverb, "owner/repo", "7", "--json"])
    assert runner is not None
    assert runner() == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"subverb": subverb, "pr": 7}
    if expect_warning:
        assert f"'agent-worktrees pr-watch {subverb}' is deprecated" in captured.err
        assert f"agent-pull-requests {subverb}" in captured.err
    else:
        assert captured.err == ""

    # Peer suppression still silences the fast-read path.
    monkeypatch.setenv(pr_deprecation.INTERNAL_PR_PEER_ENV, "1")
    runner_peer = current_roster_entry.select_read(["pr-watch", subverb, "owner/repo", "7", "--json"])
    assert runner_peer is not None
    assert runner_peer() == 0
    captured_peer = capsys.readouterr()
    assert json.loads(captured_peer.out) == {"subverb": subverb, "pr": 7}
    assert captured_peer.err == ""


def test_console_entry_fast_read_warns_without_importing_main() -> None:
    import os
    import subprocess
    import sys

    env = {
        k: v for k, v in os.environ.items()
        if k not in (pr_deprecation.INTERNAL_PR_PEER_ENV, pr_deprecation.QUIET_DEPRECATION_ENV)
    }
    code = (
        "import json, sys; "
        "from agent_worktrees import current_roster_entry, pr_cli; "
        "pr_cli.cmd_pr_watch_dispatch = lambda argv: (print(json.dumps({'argv': argv})), 0)[1]; "
        "sys.argv = ['agent-worktrees', 'pr-watch', 'diff', 'owner/repo', '7', '--json']; "
        "rc = 0\n"
        "try:\n"
        "    current_roster_entry.console_entry()\n"
        "except SystemExit as exc:\n"
        "    rc = int(exc.code or 0)\n"
        "assert 'agent_worktrees.__main__' not in sys.modules, 'unexpected __main__ import'\n"
        "raise SystemExit(rc)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True, text=True, env=env, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {"argv": ["diff", "owner/repo", "7", "--json"]}
    assert "'agent-worktrees pr-watch diff' is deprecated" in proc.stderr
    assert "agent-pull-requests diff" in proc.stderr
