"""Tests for native agent-pull-requests close front door with --claimant-dir."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from agent_pull_requests import __main__ as cli, native_close

HEAD_SHA = "a" * 40
OTHER_SHA = "b" * 40
REPO = "example-org/example-repo"


def _caps(provider: str = "github", *, pr_close: bool = True) -> dict[str, Any]:
    return {
        "schema": "agent-worktrees.pr-author-capabilities",
        "version": 1,
        "repo": REPO,
        "provider": provider,
        "operations": {"pr-close": pr_close},
    }


def _ok_close(
    *,
    provider: str = "github",
    actor: str = "octocat",
    with_comment: bool = False,
    head: str = HEAD_SHA,
    reconciled: bool | None = None,
) -> dict[str, Any]:
    receipt: dict[str, Any] = {
        "state": "closed",
        "url": f"https://example.test/{REPO}/pull/7",
        "closed_head": head,
    }
    if with_comment:
        if provider == "azure-devops":
            receipt["comment"] = {"thread_id": 88}
        else:
            receipt["comment"] = {"id": 501, "url": f"https://example.test/{REPO}/pull/7#issuecomment-501"}
    payload: dict[str, Any] = {
        "schema": native_close.CLOSE_SCHEMA,
        "version": 1,
        "repo": REPO,
        "number": 7,
        "operation_id": "op-close-1",
        "expected_head": HEAD_SHA,
        "observed_head": head,
        "provider": provider,
        "actor": actor,
        "ok": True,
        "reason": "confirmed",
        "error": "",
        "receipt": receipt,
        "actions": {
            "comment": {"status": "confirmed" if with_comment else "skipped"},
            "close": {"status": "confirmed"},
        },
    }
    if reconciled is not None:
        payload["reconciled"] = reconciled
    return payload


def _run_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    rc = cli.main(argv)
    out = capsys.readouterr().out
    return rc, json.loads(out)


def test_native_close_refuses_without_confirm_before_spawning(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[list[str]] = []

    def fail_run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        raise AssertionError("must not invoke worktrees without --confirm")

    monkeypatch.setattr("agent_pull_requests.native_close.run_command", fail_run)
    monkeypatch.setattr("agent_pull_requests.native_author.run_command", fail_run)
    monkeypatch.setattr("agent_pull_requests.native_cli.command_path", lambda _v: "/fake/aw")

    rc, payload = _run_cli([
        "close", "--repo", REPO, "--number", "7",
        "--expected-head", HEAD_SHA, "--operation-id", "op-no-confirm",
        "--worktrees-command", "/fake/aw", "--json",
    ], capsys)
    assert rc == 1
    assert payload["schema"] == native_close.CLOSE_SCHEMA
    assert payload["ok"] is False
    assert payload["reason"] == "confirmation-required"
    assert payload["actions"] == {"comment": {"status": "skipped"}, "close": {"status": "not-attempted"}}
    assert calls == []


def test_native_close_refuses_when_owner_lacks_pr_close_capability(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("agent_pull_requests.native_cli.command_path", lambda _v: "/fake/aw")
    monkeypatch.setattr(
        "agent_pull_requests.native_author.run_command",
        lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, json.dumps(_caps(pr_close=False)), ""),
    )

    rc, payload = _run_cli([
        "close", "--repo", REPO, "--number", "7",
        "--expected-head", HEAD_SHA, "--operation-id", "op-old-owner",
        "--confirm", "--worktrees-command", "/fake/aw", "--json",
    ], capsys)
    assert rc == 1
    assert payload["ok"] is False
    assert payload["actions"] == {"comment": {"status": "skipped"}, "close": {"status": "not-attempted"}}
    assert "does not advertise" in payload["error"]


def test_native_close_forwards_comment_file_and_validates_confirmed_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    note = tmp_path / "close-note.md"
    note.write_text("Closing superseded PR.\n", encoding="utf-8")
    dispatched: list[list[str]] = []

    monkeypatch.setattr("agent_pull_requests.native_cli.command_path", lambda _v: "/fake/aw")
    monkeypatch.setattr(
        "agent_pull_requests.native_author.run_command",
        lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, json.dumps(_caps("github")), ""),
    )

    def fake_close_run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        dispatched.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, json.dumps(_ok_close(with_comment=True)), "")

    monkeypatch.setattr("agent_pull_requests.native_close.run_command", fake_close_run)

    rc, payload = _run_cli([
        "close", "--repo", REPO, "--number", "7",
        "--expected-head", HEAD_SHA, "--operation-id", "op-close-1",
        "--confirm", "--comment-file", str(note),
        "--worktrees-command", "/fake/aw", "--json",
    ], capsys)
    assert rc == 0
    assert payload["ok"] is True
    assert payload["actions"] == {"comment": {"status": "confirmed"}, "close": {"status": "confirmed"}}
    assert len(dispatched) == 1
    assert "pr-author-close" in dispatched[0]
    assert "--confirm" in dispatched[0]
    assert f"--comment-file={note.resolve()}" in dispatched[0]


def test_native_close_rejects_mismatched_closed_head_as_unknown(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("agent_pull_requests.native_cli.command_path", lambda _v: "/fake/aw")
    monkeypatch.setattr(
        "agent_pull_requests.native_author.run_command",
        lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, json.dumps(_caps("gitea")), ""),
    )
    bad = _ok_close(provider="gitea", actor="bot", head=OTHER_SHA)
    monkeypatch.setattr(
        "agent_pull_requests.native_close.run_command",
        lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, json.dumps(bad), ""),
    )

    rc, payload = _run_cli([
        "close", "--repo", REPO, "--number", "7",
        "--expected-head", HEAD_SHA, "--operation-id", "op-close-1",
        "--confirm", "--worktrees-command", "/fake/aw", "--json",
    ], capsys)
    assert rc == 1
    assert payload["ok"] is False
    assert payload["actions"]["close"]["status"] == "unknown"
    assert payload["reason"] == "owner-unconfirmed"
    assert payload["owner_observation"]["observed_head"] == OTHER_SHA


def test_native_close_rejects_empty_comment_file_and_invalid_inputs(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("agent_pull_requests.native_cli.command_path", lambda _v: "/fake/aw")

    rc, payload = _run_cli([
        "close", "--repo", REPO, "--number", "7",
        "--expected-head", HEAD_SHA, "--operation-id", "op-empty-cf",
        "--confirm", "--comment-file", "",
        "--worktrees-command", "/fake/aw", "--json",
    ], capsys)
    assert rc == 1
    assert payload["ok"] is False
    assert payload["actions"] == {"comment": {"status": "not-attempted"}, "close": {"status": "not-attempted"}}
    assert "--comment-file" in payload["error"]


def test_native_close_real_subprocess_arbitrary_cwd_claimant_dir_scrubs_git_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    claimant = tmp_path / "claimant-wt"
    claimant.mkdir()
    outside = tmp_path / "outside-cwd"
    outside.mkdir()
    note = outside / "rel-note.txt"
    note.write_text("Operator approved close.\n", encoding="utf-8")
    record = tmp_path / "invocations.jsonl"

    stub = tmp_path / "fake_aw.py"
    stub.write_text(
        f"""#!{sys.executable}
import json, os, sys
argv = sys.argv[1:]
with open({str(record)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{
        "argv": argv,
        "cwd": os.getcwd(),
        "git_dir": os.environ.get("GIT_DIR"),
        "git_wt": os.environ.get("GIT_WORK_TREE"),
    }}) + "\\n")
if argv[0] == "pr-author-capabilities":
    print({json.dumps(_caps("azure-devops"))!r})
    sys.exit(0)
print({json.dumps(_ok_close(provider="azure-devops", actor="ado-uid-1", with_comment=True))!r})
sys.exit(0)
""",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    if os.name == "nt":
        pytest.skip("POSIX executable shebang stub")

    monkeypatch.chdir(outside)
    monkeypatch.setenv("GIT_DIR", "/bogus/git-dir")
    monkeypatch.setenv("GIT_WORK_TREE", "/bogus/git-wt")

    rc, payload = _run_cli([
        "close", "--repo", REPO, "--number", "7",
        "--expected-head", HEAD_SHA, "--operation-id", "op-close-1",
        "--confirm", "--comment-file", "rel-note.txt",
        "--claimant-dir", str(claimant),
        "--worktrees-command", str(stub), "--json",
    ], capsys)
    assert rc == 0
    assert payload["ok"] is True
    assert payload["provider"] == "azure-devops"

    rows = [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 2
    assert Path(rows[1]["cwd"]).resolve() == claimant.resolve()
    assert rows[1]["git_dir"] is None
    assert rows[1]["git_wt"] is None
    assert f"--comment-file={note.resolve()}" in rows[1]["argv"]


def test_native_close_preserves_partial_outcome_and_accepts_ado_thread_receipt(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("agent_pull_requests.native_cli.command_path", lambda _v: "/fake/aw")
    monkeypatch.setattr(
        "agent_pull_requests.native_author.run_command",
        lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, json.dumps(_caps("azure-devops")), ""),
    )

    # Partial failure (comment confirmed, close rejected) must pass through intact.
    partial = {
        "schema": native_close.CLOSE_SCHEMA,
        "version": 1,
        "repo": REPO,
        "number": 7,
        "operation_id": "op-close-partial",
        "expected_head": HEAD_SHA,
        "observed_head": HEAD_SHA,
        "provider": "azure-devops",
        "actor": "ado-uid-1",
        "ok": False,
        "reason": "write-rejected",
        "error": "ADO rejected PR abandon (HTTP 403)",
        "receipt": {"comment": {"thread_id": 88}},
        "actions": {
            "comment": {"status": "confirmed"},
            "close": {"status": "failed"},
        },
    }
    monkeypatch.setattr(
        "agent_pull_requests.native_close.run_command",
        lambda argv, **_kw: subprocess.CompletedProcess(argv, 1, json.dumps(partial), ""),
    )
    rc, payload = _run_cli([
        "close", "--repo", REPO, "--number", "7",
        "--expected-head", HEAD_SHA, "--operation-id", "op-close-partial",
        "--confirm", "--comment", "Abandoning",
        "--worktrees-command", "/fake/aw", "--json",
    ], capsys)
    assert rc == 1
    assert payload["ok"] is False
    assert payload["reason"] == "write-rejected"
    assert payload["actions"] == {"comment": {"status": "confirmed"}, "close": {"status": "failed"}}
    assert payload["receipt"] == {"comment": {"thread_id": 88}}

    # Confirmed ADO close with thread_id comment receipt must validate cleanly.
    confirmed_ado = _ok_close(provider="azure-devops", actor="ado-uid-1", with_comment=True)
    confirmed_ado["receipt"]["comment"] = {"thread_id": 88}
    monkeypatch.setattr(
        "agent_pull_requests.native_close.run_command",
        lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, json.dumps(confirmed_ado), ""),
    )
    rc_ok, payload_ok = _run_cli([
        "close", "--repo", REPO, "--number", "7",
        "--expected-head", HEAD_SHA, "--operation-id", "op-close-1",
        "--confirm", "--comment", "Abandoning",
        "--worktrees-command", "/fake/aw", "--json",
    ], capsys)
    assert rc_ok == 0
    assert payload_ok["ok"] is True
    assert payload_ok["receipt"]["comment"] == {"thread_id": 88}


def test_native_close_validates_partial_confirmations_provider_receipts_and_interrupt(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("agent_pull_requests.native_cli.command_path", lambda _v: "/fake/aw")

    # 1. Missing provider in capability response returns structured refusal instead of KeyError.
    no_provider_caps = _caps("github")
    del no_provider_caps["provider"]
    monkeypatch.setattr(
        "agent_pull_requests.native_author.run_command",
        lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, json.dumps(no_provider_caps), ""),
    )
    rc_np, payload_np = _run_cli([
        "close", "--repo", REPO, "--number", "7",
        "--expected-head", HEAD_SHA, "--operation-id", "op-no-prov",
        "--confirm", "--worktrees-command", "/fake/aw", "--json",
    ], capsys)
    assert rc_np == 1
    assert payload_np["ok"] is False
    assert payload_np["reason"] == "admission-refused"
    assert payload_np["actions"]["close"]["status"] == "not-attempted"

    # 2. Partial confirmed comment with null actor/receipt must be rejected as owner-unconfirmed.
    monkeypatch.setattr(
        "agent_pull_requests.native_author.run_command",
        lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, json.dumps(_caps("github")), ""),
    )
    bad_partial = {
        "schema": native_close.CLOSE_SCHEMA, "version": 1,
        "repo": REPO, "number": 7, "operation_id": "op-bad-partial",
        "expected_head": HEAD_SHA, "observed_head": HEAD_SHA,
        "provider": "github", "actor": None, "ok": False,
        "reason": "write-rejected", "error": "Forbidden", "receipt": None,
        "actions": {"comment": {"status": "confirmed"}, "close": {"status": "failed"}},
    }
    monkeypatch.setattr(
        "agent_pull_requests.native_close.run_command",
        lambda argv, **_kw: subprocess.CompletedProcess(argv, 1, json.dumps(bad_partial), ""),
    )
    rc_bp, payload_bp = _run_cli([
        "close", "--repo", REPO, "--number", "7",
        "--expected-head", HEAD_SHA, "--operation-id", "op-bad-partial",
        "--confirm", "--comment", "hi", "--worktrees-command", "/fake/aw", "--json",
    ], capsys)
    assert rc_bp == 1
    assert payload_bp["reason"] == "owner-unconfirmed"
    assert payload_bp["actions"] == {"comment": {"status": "unknown"}, "close": {"status": "unknown"}}

    # 3. Wrong-provider comment receipt shape (ADO thread_id on GitHub) must be rejected.
    wrong_shape = _ok_close(provider="github", actor="octocat", with_comment=True)
    wrong_shape["receipt"]["comment"] = {"thread_id": 88}
    monkeypatch.setattr(
        "agent_pull_requests.native_close.run_command",
        lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, json.dumps(wrong_shape), ""),
    )
    rc_ws, payload_ws = _run_cli([
        "close", "--repo", REPO, "--number", "7",
        "--expected-head", HEAD_SHA, "--operation-id", "op-close-1",
        "--confirm", "--comment", "hi", "--worktrees-command", "/fake/aw", "--json",
    ], capsys)
    assert rc_ws == 1
    assert payload_ws["reason"] == "owner-unconfirmed"

    # 4. KeyboardInterrupt after dispatch must emit structured owner-unconfirmed envelope.
    def _interrupt(_argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        raise KeyboardInterrupt()

    monkeypatch.setattr("agent_pull_requests.native_close.run_command", _interrupt)
    rc_ki, payload_ki = _run_cli([
        "close", "--repo", REPO, "--number", "7",
        "--expected-head", HEAD_SHA, "--operation-id", "op-interrupt-1",
        "--confirm", "--comment", "closing", "--worktrees-command", "/fake/aw", "--json",
    ], capsys)
    assert rc_ki == 1
    assert payload_ki["ok"] is False
    assert payload_ki["reason"] == "owner-unconfirmed"
    assert payload_ki["operation_id"] == "op-interrupt-1"
    assert payload_ki["actions"] == {"comment": {"status": "unknown"}, "close": {"status": "unknown"}}


