"""Selected-runtime GitHub thread resolution and reopening frontend controls."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
from typing import Any

import pytest

from agent_pull_requests import __main__ as cli, native_author, native_thread_resolution

FP = "sha256:" + "a" * 64
THREAD_NODE = "PRRT_kwDOAA0001"


def _gh_support(*, reopen: bool = True) -> dict[str, Any]:
    ops: dict[str, Any] = {"thread-resolve": True, "worker-policy-config": True}
    if reopen:
        ops["thread-reopen"] = True
    return {
        "schema": "agent-worktrees.pr-author-capabilities",
        "version": 1,
        "repo": "octo/widget",
        "provider": "github",
        "operations": ops,
    }


def _ado_support() -> dict[str, Any]:
    return {
        "schema": "agent-worktrees.pr-author-capabilities",
        "version": 1,
        "repo": "Project/repository",
        "provider": "azure-devops",
        "operations": {
            "thread-resolve": True,
            "thread-reopen": True,
            "worker-policy-config": True,
        },
    }


def _gh_result(
    *, reopening: bool = False, status: str = "confirmed", readback_status: str = "resolved",
) -> dict[str, Any]:
    action_key = "reopening" if reopening else "resolution"
    schema = "agent-worktrees.pr-thread-reopen" if reopening else "agent-worktrees.pr-thread-resolve"
    reason = ("reopened" if reopening else "resolved") if status == "confirmed" else "operation-consumed"
    return {
        "schema": schema,
        "version": 1,
        "repo": "octo/widget",
        "number": 7,
        "thread": THREAD_NODE,
        "operation_id": "op:gh-1",
        "provider": "github",
        "actor": "reviewer-bot",
        "expected_candidate": FP,
        "expected_thread": FP,
        "observed_candidate": {"fingerprint": FP},
        "observed_thread": {"id": THREAD_NODE, "status": readback_status, "fingerprint": FP},
        "ok": status == "confirmed",
        "actions": {action_key: {"status": status}},
        "reason": reason,
        "error": "" if status == "confirmed" else "Retain the original operation; do not replay",
    }


@pytest.fixture
def command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(cli, "_WATCH_INVOCATION", None)
    path = tmp_path / "selected-owner"
    path.touch()
    return str(path)


def _stub(
    monkeypatch: pytest.MonkeyPatch, declaration: Any, value: Any, code: int | None = None,
) -> list[list[str]]:
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        _ = kwargs
        calls.append(argv)
        if argv[1] == "pr-author-capabilities":
            if isinstance(declaration, Exception):
                raise declaration
            return subprocess.CompletedProcess(argv, 0, json.dumps(declaration), "")
        if isinstance(value, Exception):
            raise value
        return subprocess.CompletedProcess(
            argv,
            code if code is not None else (0 if value["ok"] else 1),
            json.dumps(value),
            "",
        )

    monkeypatch.setattr(native_author, "run_command", run)
    monkeypatch.setattr(native_thread_resolution, "run_command", run)
    return calls


@pytest.mark.parametrize("status", ["confirmed", "not-attempted", "failed", "unknown"])
def test_github_selected_thread_resolution_preserves_owner_envelope(
    command: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: str,
) -> None:
    value = _gh_result(reopening=False, status=status, readback_status="resolved")
    if status == "not-attempted":
        value["provider"] = None
    calls = _stub(monkeypatch, _gh_support(), value)
    argv = [
        "resolve-thread", "--repo", "octo/widget", "--number", "7", "--thread", THREAD_NODE,
        "--expected-candidate", FP, "--expected-thread", FP, "--operation-id", "op:gh-1",
        "--worktrees-command", command, "--json",
    ]
    assert cli.main(argv) == (0 if value["ok"] else 1)
    assert json.loads(capsys.readouterr().out) == value
    assert len(calls) == 2 and calls[1][:2] == [command, "pr-thread-resolve"]
    assert f"--thread={THREAD_NODE}" in calls[1]


@pytest.mark.parametrize("readback_status", ["active", "outdated"])
def test_github_selected_thread_reopening_accepts_active_or_outdated_readback(
    command: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    readback_status: str,
) -> None:
    value = _gh_result(reopening=True, status="confirmed", readback_status=readback_status)
    calls = _stub(monkeypatch, _gh_support(), value)
    argv = [
        "reopen-thread", "--repo", "octo/widget", "--number", "7", "--thread", THREAD_NODE,
        "--expected-candidate", FP, "--expected-thread", FP, "--operation-id", "op:gh-1",
        "--worktrees-command", command, "--json",
    ]
    assert cli.main(argv) == 0
    assert json.loads(capsys.readouterr().out) == value
    assert len(calls) == 2 and calls[1][:2] == [command, "pr-thread-reopen"]


def test_github_reopening_rejects_resolved_readback_as_unknown(
    command: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bad_value = _gh_result(reopening=True, status="confirmed", readback_status="resolved")
    calls = _stub(monkeypatch, _gh_support(), bad_value)
    argv = [
        "reopen-thread", "--repo", "octo/widget", "--number", "7", "--thread", THREAD_NODE,
        "--expected-candidate", FP, "--expected-thread", FP, "--operation-id", "op:gh-1",
        "--worktrees-command", command, "--json",
    ]
    assert cli.main(argv) == 1
    body = json.loads(capsys.readouterr().out)
    assert body["actions"]["reopening"]["status"] == "unknown"
    assert len(calls) == 2


def test_provider_thread_id_mismatch_refuses_before_dispatch(
    command: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls_ado = _stub(monkeypatch, _ado_support(), _gh_result())
    argv_ado = [
        "resolve-thread", "--repo", "Project/repository", "--number", "7", "--thread", THREAD_NODE,
        "--expected-candidate", FP, "--expected-thread", FP, "--operation-id", "op:mismatch-ado",
        "--worktrees-command", command, "--json",
    ]
    assert cli.main(argv_ado) == 1
    assert json.loads(capsys.readouterr().out)["actions"]["resolution"]["status"] == "not-attempted"
    assert len(calls_ado) == 1

    calls_gh = _stub(monkeypatch, _gh_support(), _gh_result())
    argv_gh = [
        "resolve-thread", "--repo", "octo/widget", "--number", "7", "--thread", "9",
        "--expected-candidate", FP, "--expected-thread", FP, "--operation-id", "op:mismatch-gh",
        "--worktrees-command", command, "--json",
    ]
    assert cli.main(argv_gh) == 1
    assert json.loads(capsys.readouterr().out)["actions"]["resolution"]["status"] == "not-attempted"
    assert len(calls_gh) == 1


def test_github_reopen_without_reopen_capability_refuses_before_dispatch(
    command: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls = _stub(monkeypatch, _gh_support(reopen=False), _gh_result(reopening=True, readback_status="active"))
    argv = [
        "reopen-thread", "--repo", "octo/widget", "--number", "7", "--thread", THREAD_NODE,
        "--expected-candidate", FP, "--expected-thread", FP, "--operation-id", "op:gh-1",
        "--worktrees-command", command, "--json",
    ]
    assert cli.main(argv) == 1
    assert json.loads(capsys.readouterr().out)["actions"]["reopening"]["status"] == "not-attempted"
    assert len(calls) == 1
