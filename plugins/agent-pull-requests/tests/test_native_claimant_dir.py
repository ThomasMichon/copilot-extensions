"""Arbitrary-CWD claimant custody (--claimant-dir) across native PR commands."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from typing import Any

import pytest

from agent_pull_requests import (
    __main__ as cli,
    native_author,
    native_cli,
    native_reviewer_request,
    native_thread_resolution,
)

_CANDIDATE_FP = "sha256:" + "a" * 64
_THREAD_FP = "sha256:" + "b" * 64
_AFTER_FP = "sha256:" + "c" * 64
_HEAD_SHA = "d" * 40
_GIT_SELECTORS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_PREFIX",
)


def _fake_worktrees_bin(tmp_path: Path) -> Path:
    cmd = tmp_path / ("aw.exe" if os.name == "nt" else "aw")
    cmd.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    return cmd


def _caps_payload(repo: str, provider: str = "github") -> dict[str, Any]:
    return {
        "schema": "agent-worktrees.pr-author-capabilities",
        "version": 1,
        "repo": repo,
        "provider": provider,
        "operations": {
            "qualified-create": True,
            "metadata-update": True,
            "source-push": True,
            "draft-ready": True,
            "reviewer-request": provider == "github",
            "thread-resolve": provider in ("azure-devops", "github"),
            "thread-reopen": provider in ("azure-devops", "github"),
            "worker-policy-config": True,
            "local-source-complete": True,
        },
    }


def _poison_git_env(monkeypatch: pytest.MonkeyPatch, sibling: Path) -> None:
    monkeypatch.setenv("GIT_DIR", str(sibling / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(sibling))
    monkeypatch.setenv("GIT_INDEX_FILE", str(sibling / ".git" / "index"))
    monkeypatch.setenv("GIT_COMMON_DIR", str(sibling / ".git"))
    monkeypatch.setenv("GIT_OBJECT_DIRECTORY", str(sibling / ".git" / "objects"))
    monkeypatch.setenv("GIT_ALTERNATE_OBJECT_DIRECTORIES", str(sibling / "alt"))
    monkeypatch.setenv("GIT_PREFIX", "subdir/")


def _assert_sanitized_env(env: dict[str, str] | None) -> None:
    assert env is not None
    upper = {key.upper() for key in env}
    for selector in _GIT_SELECTORS:
        assert selector not in upper


def test_author_capabilities_advertises_claimant_dir_and_runs_in_claimant_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_worktrees_bin(tmp_path)
    claimant = tmp_path / "claimant-wt"
    claimant.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    sibling = tmp_path / "sibling-wt"
    sibling.mkdir()
    monkeypatch.chdir(outside)
    _poison_git_env(monkeypatch, sibling)

    seen: list[tuple[list[str], Any, dict[str, str] | None]] = []

    def fake_run(
        argv: list[str], *, timeout: float, cwd: Any = None, env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        seen.append((argv, cwd, env))
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(_caps_payload("octo/repo")), stderr="")

    monkeypatch.setattr(native_author, "run_command", fake_run)
    rc = cli.main([
        "author-capabilities",
        "--repo", "octo/repo",
        "--worktrees-command", str(aw),
        "--claimant-dir", str(claimant),
        "--json",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["frontend"]["claimant-dir"] is True
    assert payload["frontend"]["worker-policy-config"] is True
    assert len(seen) == 1
    assert seen[0][1] == claimant
    _assert_sanitized_env(seen[0][2])


def test_native_create_anchors_relative_paths_and_runs_in_claimant_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_worktrees_bin(tmp_path)
    claimant = tmp_path / "claimant-wt"
    claimant.mkdir()
    caller_dir = tmp_path / "caller-dir"
    caller_dir.mkdir()
    body_file = caller_dir / "body.md"
    body_file.write_text("Hello\n", encoding="utf-8")
    source_ws = caller_dir / "source-repo"
    source_ws.mkdir()
    worker_cfg = caller_dir / "worker.yaml"
    worker_cfg.write_text("repo_name: pr-worker\n", encoding="utf-8")
    sibling = tmp_path / "sibling"
    sibling.mkdir()
    monkeypatch.chdir(caller_dir)
    _poison_git_env(monkeypatch, sibling)

    calls: list[tuple[list[str], Any, dict[str, str] | None]] = []

    def fake_run(
        argv: list[str], *, timeout: float, cwd: Any = None, env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        calls.append((argv, cwd, env))
        if argv[1] == "pr-author-capabilities":
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps(_caps_payload("octo/repo")), stderr="",
            )
        return subprocess.CompletedProcess(
            argv, 0,
            stdout=json.dumps({
                "repo": "octo/repo",
                "number": 42,
                "pr_opened": True,
                "url": "https://github.com/octo/repo/pull/42",
            }),
            stderr="",
        )

    monkeypatch.setattr(native_author, "run_command", fake_run)
    monkeypatch.setattr(native_cli, "run_command", fake_run)

    rc = cli.main([
        "create",
        "--repo", "octo/repo",
        "--head", "feature/x",
        "--title", "Ship X",
        "--body-file", "body.md",
        "--source-workspace", "source-repo",
        "--expected-head", _HEAD_SHA,
        "--config", "worker.yaml",
        "--worktrees-command", str(aw),
        "--claimant-dir", str(claimant),
        "--json",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["number"] == 42
    assert len(calls) == 2
    for argv, cwd, env in calls:
        assert cwd == claimant
        _assert_sanitized_env(env)
    create_argv = calls[1][0]
    assert f"--body-file={body_file}" in create_argv
    assert f"--source-workspace={source_ws}" in create_argv
    assert f"--config={worker_cfg.resolve()}" in create_argv


def test_native_update_push_ready_merge_nudge_and_thread_ops_honor_claimant_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_worktrees_bin(tmp_path)
    claimant = tmp_path / "claimant-wt"
    claimant.mkdir()
    caller_dir = tmp_path / "caller-dir"
    caller_dir.mkdir()
    rel_body = caller_dir / "update-body.md"
    rel_body.write_text("Updated body\n", encoding="utf-8")
    rel_ws = caller_dir / "push-ws"
    rel_ws.mkdir()
    sibling = tmp_path / "sibling"
    sibling.mkdir()
    monkeypatch.chdir(caller_dir)
    _poison_git_env(monkeypatch, sibling)

    seen: list[tuple[list[str], Any, dict[str, str] | None]] = []

    def fake_run(
        argv: list[str], *, timeout: float, cwd: Any = None, env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        seen.append((argv, cwd, env))
        sub = argv[1]
        if sub == "pr-author-capabilities":
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps(_caps_payload("octo/repo", "github")), stderr="",
            )
        if sub == "pr-update":
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps({
                    "schema": "agent-worktrees.pr-metadata", "version": 1,
                    "repo": "octo/repo", "number": 7, "provider": "github",
                    "ok": True, "publication_retained": True,
                    "actions": {"description": {"status": "confirmed", "changed": True}},
                }),
                stderr="",
            )
        if sub == "pr-push":
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps({
                    "repo": "octo/repo", "ok": True, "branch": "feat/p",
                    "head": _HEAD_SHA, "observed_head": _HEAD_SHA, "publication_state": "pushed",
                }),
                stderr="",
            )
        if sub == "pr-author-ready":
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps({
                    "schema": "agent-worktrees.pr-ready", "version": 1,
                    "repo": "octo/repo", "number": 7, "provider": "github", "ok": True,
                    "actions": {"draft": {"status": "confirmed"}},
                }),
                stderr="",
            )
        if sub == "pr-merge":
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps({"repo": "octo/repo", "pr": 7, "merged": True}), stderr="",
            )
        if sub == "pr-author-nudge":
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps({
                    "schema": "agent-worktrees.pr-review-request", "version": 1,
                    "repo": "octo/repo", "number": 7, "provider": "github", "ok": True,
                    "supported": True, "requested": True, "reviewer": "copilot-pull-request-reviewer[bot]",
                    "actions": {"review_request": {"status": "accepted"}},
                }),
                stderr="",
            )
        if sub in ("pr-thread-resolve", "pr-thread-reopen"):
            reopening = sub == "pr-thread-reopen"
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps({
                    "schema": "agent-worktrees.pr-thread-reopen" if reopening else "agent-worktrees.pr-thread-resolve",
                    "version": 1,
                    "repo": "octo/repo", "number": 7, "thread": "PRRT_kwDO_test",
                    "operation_id": "op-1", "provider": "github", "actor": "octocat", "ok": True,
                    "expected_candidate": _CANDIDATE_FP, "expected_thread": _THREAD_FP,
                    "observed_candidate": {"fingerprint": _CANDIDATE_FP},
                    "observed_thread": {
                        "id": "PRRT_kwDO_test",
                        "status": "active" if reopening else "resolved",
                        "fingerprint": _AFTER_FP,
                    },
                    "reason": "reopened" if reopening else "resolved",
                    "actions": {"reopening" if reopening else "resolution": {"status": "confirmed"}},
                }),
                stderr="",
            )
        raise AssertionError(f"unexpected subcommand: {argv}")

    monkeypatch.setattr(native_author, "run_command", fake_run)
    monkeypatch.setattr(native_cli, "run_command", fake_run)
    monkeypatch.setattr(native_reviewer_request, "run_command", fake_run)
    monkeypatch.setattr(native_thread_resolution, "run_command", fake_run)

    # update (with relative --body-file anchored to caller_dir)
    assert cli.main([
        "update", "--repo", "octo/repo", "--number", "7",
        "--body-file", "update-body.md",
        "--worktrees-command", str(aw), "--claimant-dir", str(claimant), "--json",
    ]) == 0
    capsys.readouterr()
    assert f"--body-file={rel_body}" in seen[-1][0]

    # push (with relative --workspace anchored to caller_dir)
    assert cli.main([
        "push", "--repo", "octo/repo", "--workspace", "push-ws",
        "--head", "feat/p", "--expected-head", _HEAD_SHA,
        "--worktrees-command", str(aw), "--claimant-dir", str(claimant), "--json",
    ]) == 0
    capsys.readouterr()
    assert f"--workspace={rel_ws}" in seen[-1][0]

    # ready
    assert cli.main([
        "ready", "--repo", "octo/repo", "--number", "7",
        "--worktrees-command", str(aw), "--claimant-dir", str(claimant), "--json",
    ]) == 0
    capsys.readouterr()

    # merge
    assert cli.main([
        "merge", "--repo", "octo/repo", "--number", "7",
        "--worktrees-command", str(aw), "--claimant-dir", str(claimant), "--json",
    ]) == 0
    capsys.readouterr()

    # nudge
    assert cli.main([
        "nudge", "--repo", "octo/repo", "--number", "7",
        "--worktrees-command", str(aw), "--claimant-dir", str(claimant), "--json",
    ]) == 0
    capsys.readouterr()

    # resolve-thread
    assert cli.main([
        "resolve-thread", "--repo", "octo/repo", "--number", "7",
        "--thread", "PRRT_kwDO_test",
        "--expected-candidate", _CANDIDATE_FP, "--expected-thread", _THREAD_FP,
        "--operation-id", "op-1",
        "--worktrees-command", str(aw), "--claimant-dir", str(claimant), "--json",
    ]) == 0
    capsys.readouterr()

    # reopen-thread
    assert cli.main([
        "reopen-thread", "--repo", "octo/repo", "--number", "7",
        "--thread", "PRRT_kwDO_test",
        "--expected-candidate", _CANDIDATE_FP, "--expected-thread", _THREAD_FP,
        "--operation-id", "op-1",
        "--worktrees-command", str(aw), "--claimant-dir", str(claimant), "--json",
    ]) == 0
    capsys.readouterr()

    assert len(seen) >= 13
    for _argv, cwd, env in seen:
        assert cwd == claimant
        _assert_sanitized_env(env)


@pytest.mark.parametrize("bad_mode", ["relative", "missing", "file", "control"])
def test_invalid_claimant_dir_refuses_before_peer_dispatch_preserving_envelopes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    bad_mode: str,
) -> None:
    aw = _fake_worktrees_bin(tmp_path)
    if bad_mode == "relative":
        bad = "relative/wt"
    elif bad_mode == "missing":
        bad = str(tmp_path / "missing-wt")
    elif bad_mode == "file":
        f = tmp_path / "not-dir.txt"
        f.write_text("x", encoding="utf-8")
        bad = str(f)
    else:
        bad = str(tmp_path) + "\n"

    def must_not_run(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        pytest.fail("peer subprocess must not run when --claimant-dir is invalid")

    monkeypatch.setattr(native_author, "run_command", must_not_run)
    monkeypatch.setattr(native_cli, "run_command", must_not_run)
    monkeypatch.setattr(native_reviewer_request, "run_command", must_not_run)
    monkeypatch.setattr(native_thread_resolution, "run_command", must_not_run)

    # ready preserves agent-worktrees.pr-ready v1 not-attempted envelope
    assert cli.main([
        "ready", "--repo", "octo/repo", "--number", "9",
        "--worktrees-command", str(aw), "--claimant-dir", bad, "--json",
    ]) == 1
    ready_out = json.loads(capsys.readouterr().out)
    assert ready_out["schema"] == "agent-worktrees.pr-ready"
    assert ready_out["actions"]["draft"]["status"] == "not-attempted"
    assert "--claimant-dir" in ready_out["error"]

    # nudge preserves agent-worktrees.pr-review-request v1 not-attempted envelope
    assert cli.main([
        "nudge", "--repo", "octo/repo", "--number", "9",
        "--worktrees-command", str(aw), "--claimant-dir", bad, "--json",
    ]) == 1
    nudge_out = json.loads(capsys.readouterr().out)
    assert nudge_out["schema"] == "agent-worktrees.pr-review-request"
    assert nudge_out["actions"]["review_request"]["status"] == "not-attempted"
    assert "--claimant-dir" in nudge_out["error"]

    # resolve-thread preserves agent-worktrees.pr-thread-resolve v1 not-attempted envelope
    assert cli.main([
        "resolve-thread", "--repo", "octo/repo", "--number", "9",
        "--thread", "PRRT_kwDO_test",
        "--expected-candidate", _CANDIDATE_FP, "--expected-thread", _THREAD_FP,
        "--operation-id", "op-bad",
        "--worktrees-command", str(aw), "--claimant-dir", bad, "--json",
    ]) == 1
    res_out = json.loads(capsys.readouterr().out)
    assert res_out["schema"] == "agent-worktrees.pr-thread-resolve"
    assert res_out["actions"]["resolution"]["status"] == "not-attempted"
    assert "--claimant-dir" in res_out["error"]

    # create and merge refuse before dispatch
    for cmd_args in (
        ["create", "--repo", "octo/repo", "--head", "f", "--title", "T",
         "--worktrees-command", str(aw), "--claimant-dir", bad, "--json"],
        ["merge", "--repo", "octo/repo", "--number", "9",
         "--worktrees-command", str(aw), "--claimant-dir", bad, "--json"],
        ["update", "--repo", "octo/repo", "--number", "9", "--title", "T",
         "--worktrees-command", str(aw), "--claimant-dir", bad, "--json"],
        ["author-capabilities", "--repo", "octo/repo",
         "--worktrees-command", str(aw), "--claimant-dir", bad, "--json"],
    ):
        assert cli.main(cmd_args) == 1
        out = json.loads(capsys.readouterr().out)
        assert "--claimant-dir" in out["error"]


def test_anchor_caller_path_does_not_expand_empty_or_absolute_paths() -> None:
    assert native_author.anchor_caller_path("", has_claimant_dir=True) == ""
    assert native_author.anchor_caller_path("a\x00b", has_claimant_dir=True) == "a\x00b"
    abs_path = str(Path.cwd().resolve() / "already-abs")
    assert native_author.anchor_caller_path(abs_path, has_claimant_dir=True) == abs_path
    assert native_author.anchor_caller_path("rel/path", has_claimant_dir=False) == "rel/path"


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink semantics")
def test_anchor_caller_path_preserves_symlink_dotdot_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    caller = tmp_path / "caller"
    caller.mkdir()
    (caller / "body.md").write_text("WRONG-CALLER-BODY", encoding="utf-8")

    target = tmp_path / "target"
    nested = target / "nested"
    nested.mkdir(parents=True)
    (target / "body.md").write_text("RIGHT-TARGET-BODY", encoding="utf-8")

    (caller / "link").symlink_to(nested)
    claimant = tmp_path / "claimant"
    claimant.mkdir()

    monkeypatch.chdir(caller)
    anchored = native_author.anchor_caller_path("link/../body.md", has_claimant_dir=True)
    assert Path(anchored).is_absolute()
    # Even after changing directory to claimant, the anchored path still
    # traverses the symlink and resolves to target/body.md, not caller/body.md.
    monkeypatch.chdir(claimant)
    assert Path(anchored).read_text(encoding="utf-8") == "RIGHT-TARGET-BODY"


def test_anchor_path_handles_windows_drive_relative_and_root_relative_paths() -> None:
    import ntpath

    drive_cwds = {"C:": "C:\\caller", "D:": "D:\\orig-d"}

    assert native_author._anchor_path(
        "D:body.md", path_mod=ntpath, cwd="C:\\caller", drive_cwd=drive_cwds.__getitem__,
    ) == "D:\\orig-d\\body.md"
    assert native_author._anchor_path(
        "D:link\\..\\body.md", path_mod=ntpath, cwd="C:\\caller", drive_cwd=drive_cwds.__getitem__,
    ) == "D:\\orig-d\\link\\..\\body.md"
    assert native_author._anchor_path(
        "D:", path_mod=ntpath, cwd="C:\\caller", drive_cwd=drive_cwds.__getitem__,
    ) == "D:\\orig-d"
    assert native_author._anchor_path(
        "\\link\\..\\body.md", path_mod=ntpath, cwd="C:\\caller", drive_cwd=drive_cwds.__getitem__,
    ) == "C:\\link\\..\\body.md"
    assert native_author._anchor_path(
        "link\\..\\body.md", path_mod=ntpath, cwd="C:\\caller", drive_cwd=drive_cwds.__getitem__,
    ) == "C:\\caller\\link\\..\\body.md"


def test_complete_and_cancel_creation_validate_claimant_dir(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    aw = _fake_worktrees_bin(tmp_path)
    rc1 = cli.main([
        "complete", "--repo", "octo/repo",
        "--expected-branch", "feat/x", "--expected-head", _HEAD_SHA,
        "--worktrees-command", str(aw), "--claimant-dir", "relative/dir", "--json",
    ])
    assert rc1 == 1
    out1 = json.loads(capsys.readouterr().out)
    assert out1["status"] == "not-attempted"
    assert "--claimant-dir" in out1["error"]

    rc2 = cli.main([
        "cancel-creation", "--worktree", "wt-1", "--creation", "cr-1",
        "--expected-revision", "1", "--reason", "r", "--confirm",
        "--worktrees-command", str(aw), "--claimant-dir", "relative/dir", "--json",
    ])
    assert rc2 == 1
    out2 = json.loads(capsys.readouterr().out)
    assert out2["frontend"]["cancellation_status"] == "not-attempted"
    assert "--claimant-dir" in out2["error"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable script seam")
def test_real_subprocess_native_ready_honors_claimant_cwd_and_strips_git_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """End-to-end process check through native_command.run_command (no monkeypatch)."""
    claimant = tmp_path / "real-claimant-wt"
    claimant.mkdir()
    outside = tmp_path / "arbitrary-outside-dir"
    outside.mkdir()
    sibling = tmp_path / "hostile-sibling"
    sibling.mkdir()
    worker_cfg = outside / "worker.yaml"
    worker_cfg.write_text("repo_name: pr-worker\n", encoding="utf-8")

    peer = tmp_path / "fake-worktrees"
    peer.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "expected_cwd = str(Path(os.environ['EXPECTED_CLAIMANT_DIR']).resolve())\n"
        "actual_cwd = str(Path.cwd().resolve())\n"
        "leaked = [k for k in os.environ if k.upper() in ("
        "'GIT_DIR','GIT_WORK_TREE','GIT_INDEX_FILE','GIT_COMMON_DIR',"
        "'GIT_OBJECT_DIRECTORY','GIT_ALTERNATE_OBJECT_DIRECTORIES','GIT_PREFIX')]\n"
        "if actual_cwd != expected_cwd or leaked:\n"
        "    print(json.dumps({'error': f'cwd={actual_cwd} leaked={leaked}'}))\n"
        "    sys.exit(1)\n"
        "cmd = sys.argv[1]\n"
        "if cmd == 'pr-author-capabilities':\n"
        "    print(json.dumps({\n"
        "        'schema': 'agent-worktrees.pr-author-capabilities', 'version': 1,\n"
        "        'repo': 'octo/repo', 'provider': 'github',\n"
        "        'operations': {'draft-ready': True, 'worker-policy-config': True},\n"
        "    }))\n"
        "elif cmd == 'pr-author-ready':\n"
        "    cfg_args = [a for a in sys.argv[2:] if a.startswith('--config=')]\n"
        "    assert cfg_args and Path(cfg_args[0].split('=', 1)[1]).is_file()\n"
        "    print(json.dumps({\n"
        "        'schema': 'agent-worktrees.pr-ready', 'version': 1,\n"
        "        'repo': 'octo/repo', 'number': 19, 'provider': 'github', 'ok': True,\n"
        "        'actions': {'draft': {'status': 'confirmed'}},\n"
        "    }))\n"
        "else:\n"
        "    sys.exit(2)\n",
        encoding="utf-8",
    )
    peer.chmod(peer.stat().st_mode | stat.S_IXUSR)

    monkeypatch.chdir(outside)
    _poison_git_env(monkeypatch, sibling)
    monkeypatch.setenv("EXPECTED_CLAIMANT_DIR", str(claimant))

    rc = cli.main([
        "ready",
        "--repo", "octo/repo",
        "--number", "19",
        "--config", "worker.yaml",
        "--worktrees-command", str(peer),
        "--claimant-dir", str(claimant),
        "--json",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["actions"]["draft"]["status"] == "confirmed"
