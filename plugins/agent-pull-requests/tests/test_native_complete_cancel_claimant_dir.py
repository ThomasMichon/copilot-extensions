"""Arbitrary-CWD ``--claimant-dir`` custody for native ``complete`` and ``cancel-creation``."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from agent_pull_requests import (
    __main__ as cli,
    native_author,
    native_creation_cancel as cancel_native,
    native_source_complete as complete_native,
)

HEAD = "a" * 40
BRANCH = "feature/topic"
REPO = "example/project"
WORKTREE = "example-20261108-123456-abcd"
CREATION = "immutable-attempt"
REASON = "Superseded after review; retain source."


def _complete_capability() -> dict[str, Any]:
    return {
        "schema": "agent-worktrees.pr-author-capabilities",
        "version": 1,
        "repo": REPO,
        "provider": "gitea",
        "operations": {"local-source-complete": True},
    }


def _complete_receipt() -> dict[str, Any]:
    return {
        "schema": complete_native.SCHEMA,
        "version": 1,
        "repo": REPO,
        "dry_run": False,
        "source": {"worktree_id": WORKTREE, "branch": BRANCH, "expected_head": HEAD},
        "ok": True,
        "status": "confirmed",
        "result": {
            "success": True,
            "action": "fast-forwarded",
            "worktree_id": WORKTREE,
            "branch": BRANCH,
        },
    }


def _cancel_discovery() -> dict[str, Any]:
    return {
        "worktree_id": WORKTREE,
        "creation_cancellation_contract": cancel_native.CONTRACT,
        "prs": [{"pr_id": CREATION, "pr_revision": 9}],
    }


def _cancel_receipt() -> dict[str, Any]:
    return {
        "contract": cancel_native.CONTRACT,
        "worktree_id": WORKTREE,
        "pr_id": CREATION,
        "pr_revision": 10,
        "success": True,
        "state": "abandoned",
        "creation_cancelled": True,
        "already_cancelled": False,
        "provider_closed": False,
        "claim_released": False,
    }


def _make_receiver(tmp_path: Path, name: str, script: str) -> Path:
    if os.name == "nt":
        target = tmp_path / f"{name}.py"
        target.write_text(script, encoding="utf-8")
        wrapper = tmp_path / f"{name}.ps1"
        py = sys.executable.replace("'", "''")
        tp = str(target).replace("'", "''")
        wrapper.write_text(f"& '{py}' '{tp}' @args\nexit $LASTEXITCODE\n", encoding="utf-8")
        return wrapper
    wrapper = tmp_path / name
    wrapper.write_text(f"#!{sys.executable}\n{script}", encoding="utf-8")
    wrapper.chmod(0o700)
    return wrapper


def test_complete_claimant_dir_forwards_cwd_and_scrubs_env_on_both_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "_WATCH_INVOCATION", None)
    monkeypatch.setenv("GIT_DIR", "/stale/.git")
    monkeypatch.setenv("GIT_WORK_TREE", "/stale")
    monkeypatch.setenv("GIT_INDEX_FILE", "/stale/.git/index")
    monkeypatch.setenv("GIT_COMMON_DIR", "/stale/.git")
    monkeypatch.setenv("GIT_PREFIX", "sub/")
    claimant = tmp_path / "claimant-wt"
    claimant.mkdir()
    cmd = tmp_path / "selected-worktrees"
    cmd.touch()

    recorded: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded.append((argv, kwargs))
        body = _complete_capability() if len(recorded) == 1 else _complete_receipt()
        return subprocess.CompletedProcess(argv, 0, json.dumps(body), "")

    monkeypatch.setattr(complete_native, "run_command", fake_run)
    monkeypatch.setattr(native_author, "run_command", fake_run)

    rc = cli.main([
        "complete", f"--repo={REPO}", f"--expected-branch={BRANCH}", f"--expected-head={HEAD}",
        "--worktrees-command", str(cmd), "--claimant-dir", str(claimant), "--json",
    ])
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == _complete_receipt()
    assert len(recorded) == 2
    assert recorded[0][0][1] == "pr-author-capabilities"
    assert recorded[1][0][1] == "pr-complete"
    for _, kw in recorded:
        assert kw["cwd"] == claimant
        env = kw["env"]
        for leaked in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX"):
            assert leaked not in env


def test_complete_invalid_claimant_dir_refuses_before_capability_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "_WATCH_INVOCATION", None)
    cmd = tmp_path / "selected-worktrees"
    cmd.touch()
    not_a_dir = tmp_path / "file.txt"
    not_a_dir.write_text("x", encoding="utf-8")

    calls: list[list[str]] = []

    def forbidden(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        raise AssertionError("must not invoke subprocess on invalid --claimant-dir")

    monkeypatch.setattr(complete_native, "run_command", forbidden)
    monkeypatch.setattr(native_author, "run_command", forbidden)

    for bad in ("relative/dir", str(tmp_path / "missing"), str(not_a_dir)):
        rc = cli.main([
            "complete", f"--repo={REPO}", f"--expected-branch={BRANCH}", f"--expected-head={HEAD}",
            "--worktrees-command", str(cmd), "--claimant-dir", bad, "--json",
        ])
        assert rc == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload["status"] == "not-attempted"
        assert payload["ok"] is False
    assert not calls


def test_cancel_creation_claimant_dir_forwards_cwd_and_scrubs_env_on_both_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "_WATCH_INVOCATION", None)
    monkeypatch.setenv("GIT_DIR", "/stale/.git")
    monkeypatch.setenv("GIT_WORK_TREE", "/stale")
    monkeypatch.setenv("GIT_INDEX_FILE", "/stale/.git/index")
    monkeypatch.setenv("GIT_COMMON_DIR", "/stale/.git")
    monkeypatch.setenv("GIT_PREFIX", "sub/")
    claimant = tmp_path / "claimant-wt"
    claimant.mkdir()
    cmd = tmp_path / "selected-worktrees"
    cmd.touch()

    recorded: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded.append((argv, kwargs))
        body = _cancel_discovery() if len(recorded) == 1 else _cancel_receipt()
        return subprocess.CompletedProcess(argv, 0, json.dumps(body), "")

    monkeypatch.setattr(cancel_native, "run_command", fake_run)

    rc = cli.main([
        "cancel-creation", "--worktree", WORKTREE, "--creation", CREATION,
        "--expected-revision", "4", f"--reason={REASON}", "--confirm",
        "--worktrees-command", str(cmd), "--claimant-dir", str(claimant), "--json",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["frontend"]["cancellation_status"] == "confirmed"
    assert len(recorded) == 2
    assert recorded[0][0][1] == "pr-status"
    assert recorded[1][0][1] == "pr-abandon"
    for _, kw in recorded:
        assert kw["cwd"] == claimant
        env = kw["env"]
        for leaked in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX"):
            assert leaked not in env


def test_cancel_creation_invalid_claimant_dir_refuses_before_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "_WATCH_INVOCATION", None)
    cmd = tmp_path / "selected-worktrees"
    cmd.touch()
    not_a_dir = tmp_path / "file.txt"
    not_a_dir.write_text("x", encoding="utf-8")

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("must not resolve runtime or dispatch on invalid --claimant-dir")

    monkeypatch.setattr(cancel_native, "command_path", forbidden)
    monkeypatch.setattr(cancel_native, "run_command", forbidden)

    for bad in ("relative/dir", str(tmp_path / "missing"), str(not_a_dir)):
        rc = cli.main([
            "cancel-creation", "--worktree", WORKTREE, "--creation", CREATION,
            "--expected-revision", "4", f"--reason={REASON}", "--confirm",
            "--worktrees-command", str(cmd), "--claimant-dir", bad, "--json",
        ])
        assert rc == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload["frontend"]["cancellation_status"] == "not-attempted"


def test_real_subprocess_arbitrary_cwd_for_complete_and_cancel_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "_WATCH_INVOCATION", None)
    monkeypatch.setenv("GIT_DIR", "/stale/.git")
    monkeypatch.setenv("GIT_WORK_TREE", "/stale")
    outside = tmp_path / "outside"
    claimant = tmp_path / "claimant-wt"
    outside.mkdir()
    claimant.mkdir()
    observed_log = tmp_path / "observed.jsonl"

    script = (
        "import json, os, pathlib, sys\n"
        f"log = pathlib.Path({str(observed_log)!r})\n"
        "entry = {\n"
        "  'argv': sys.argv[1:],\n"
        "  'cwd': os.path.realpath(os.getcwd()),\n"
        "  'leaked': [k for k in ('GIT_DIR', 'GIT_WORK_TREE') if k in os.environ],\n"
        "}\n"
        "with log.open('a', encoding='utf-8') as f: f.write(json.dumps(entry) + '\\n')\n"
        "verb = sys.argv[1]\n"
        "if verb == 'pr-author-capabilities':\n"
        f"    print({json.dumps(_complete_capability())!r})\n"
        "elif verb == 'pr-complete':\n"
        f"    print({json.dumps(_complete_receipt())!r})\n"
        "elif verb == 'pr-status':\n"
        f"    print({json.dumps(_cancel_discovery())!r})\n"
        "elif verb == 'pr-abandon':\n"
        f"    print({json.dumps(_cancel_receipt())!r})\n"
        "else:\n"
        "    sys.exit(2)\n"
    )
    receiver = _make_receiver(tmp_path, "worktrees-stub", script)
    monkeypatch.chdir(outside)

    rc_complete = cli.main([
        "complete", f"--repo={REPO}", f"--expected-branch={BRANCH}", f"--expected-head={HEAD}",
        "--worktrees-command", str(receiver), "--claimant-dir", str(claimant), "--json",
    ])
    assert rc_complete == 0
    assert json.loads(capsys.readouterr().out)["status"] == "confirmed"

    rc_cancel = cli.main([
        "cancel-creation", "--worktree", WORKTREE, "--creation", CREATION,
        "--expected-revision", "4", f"--reason={REASON}", "--confirm",
        "--worktrees-command", str(receiver), "--claimant-dir", str(claimant), "--json",
    ])
    assert rc_cancel == 0
    assert json.loads(capsys.readouterr().out)["frontend"]["cancellation_status"] == "confirmed"

    rows = [json.loads(line) for line in observed_log.read_text(encoding="utf-8").splitlines()]
    assert [row["argv"][0] for row in rows] == [
        "pr-author-capabilities", "pr-complete", "pr-status", "pr-abandon",
    ]
    expected_cwd = os.path.realpath(str(claimant))
    assert all(row["cwd"] == expected_cwd for row in rows)
    assert all(row["leaked"] == [] for row in rows)
