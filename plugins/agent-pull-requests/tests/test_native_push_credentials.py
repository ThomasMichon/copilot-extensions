"""Selected-peer capability and provider readback gates for typed source push."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from agent_pull_requests import __main__ as cli, native_author
from test_native_cli import command as command


def author_capabilities() -> dict[str, Any]:
    return {
        "schema": "agent-worktrees.pr-author-capabilities", "version": 1,
        "repo": "project/repo", "provider": "azure-devops",
        "operations": {"metadata-update": True, "source-push": True, "qualified-create": True},
    }


@pytest.mark.parametrize("peer", ["current", "legacy", "rollback", "wrong-provider"])
def test_typed_source_push_probes_selected_peer_before_forwarding(
    command: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    tmp_path: Path, peer: str,
) -> None:
    support = author_capabilities()
    if peer in ("current", "wrong-provider"):
        support["operations"]["source-push-observe-credentials"] = True
    elif peer == "rollback":
        support["operations"]["source-push-observe-credentials"] = False
    if peer == "wrong-provider":
        support["provider"] = "github"
    value = {
        "ok": True, "repo": "project/repo", "head": "a" * 40, "branch": "users/demo/fix",
        "observed_head": "a" * 40, "provider_observed_head": "a" * 40, "publication_state": "pushed",
    }
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps(support if len(calls) == 1 else value), "")

    serialized = json.dumps([sys.executable, "-m", "credential_fixture"])
    monkeypatch.setattr(native_author, "run_command", run)
    result = cli.main([
        "push", "--repo", "project/repo", "--head", "users/demo/fix",
        "--workspace", str(tmp_path), "--expected-head", "a" * 40,
        "--credential-command", serialized, "--worktrees-command", command, "--json",
    ])
    payload = json.loads(capsys.readouterr().out)
    if peer == "current":
        assert result == 0 and payload == value
        assert len(calls) == 2 and f"--credential-command={serialized}" in calls[1]
    else:
        assert result != 0 and len(calls) == 1
        assert "does not advertise typed source-push" in payload["error"]


@pytest.mark.parametrize("provider_head", [None, "b" * 40])
def test_typed_push_cannot_report_success_without_selected_provider_readback(
    command: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    tmp_path: Path, provider_head: str | None,
) -> None:
    support = author_capabilities()
    support["operations"]["source-push-observe-credentials"] = True
    value: dict[str, Any] = {
        "ok": True, "repo": "project/repo", "head": "a" * 40, "branch": "users/demo/fix",
        "observed_head": "a" * 40, "publication_state": "pushed",
    }
    if provider_head is not None:
        value["provider_observed_head"] = provider_head
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps(support if len(calls) == 1 else value), "")

    monkeypatch.setattr(native_author, "run_command", run)
    assert cli.main([
        "push", "--repo", "project/repo", "--head", "users/demo/fix",
        "--workspace", str(tmp_path), "--expected-head", "a" * 40,
        "--credential-command", "[]", "--worktrees-command", command, "--json",
    ]) != 0
    assert len(calls) == 2
    assert "reconcile before retrying" in json.loads(capsys.readouterr().out)["error"]
