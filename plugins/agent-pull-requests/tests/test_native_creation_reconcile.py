"""The native reconciliation boundary never guesses support or repeats an effect."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import __main__ as cli, native_creation_reconcile as native

WORKTREE, CREATION = "example-20261108-123456-abcd", "immutable-attempt"
REASON = "Source landed via follow-up PR; no provider PR exists"


def discovery() -> dict[str, Any]:
    return {
        "worktree_id": WORKTREE,
        "creation_reconciliation_contract": native.CONTRACT,
        "pr_id": CREATION,
        "prs": [{"pr_id": CREATION, "pr_revision": 2}],
    }


def receipt(**changes: Any) -> dict[str, Any]:
    return {
        "contract": native.CONTRACT,
        "worktree_id": WORKTREE,
        "pr_id": CREATION,
        "pr_revision": 3,
        "success": True,
        "state": "abandoned",
        "creation_reconciled": True,
        "already_reconciled": False,
        "publication_outcome": "unknown",
        "provider_closed": False,
        "claim_released": False,
        **changes,
    }


@pytest.fixture
def command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(cli, "_WATCH_INVOCATION", None)
    path = tmp_path / "selected-worktrees"
    path.touch()
    return str(path)


def arguments(command: str, *extra: str) -> list[str]:
    return [
        "reconcile-creation", "--worktree", WORKTREE, "--creation", CREATION,
        "--expected-revision", "2", f"--reason={REASON}",
        "--worktrees-command", command, "--json", *extra,
    ]


def stub(monkeypatch: pytest.MonkeyPatch, support: Any, value: Any, *, code: int = 0) -> list[list[str]]:
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        body = support if len(calls) == 1 else value
        if isinstance(body, Exception):
            raise body
        return subprocess.CompletedProcess(
            argv, code if len(calls) == 2 else 0,
            body if isinstance(body, str) else json.dumps(body), "",
        )

    monkeypatch.setattr(native, "run_command", run)
    return calls


def test_no_confirmation_precedes_discovery(
    command: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("runtime selection or discovery before admission")
    monkeypatch.setattr(native, "command_path", forbidden)
    monkeypatch.setattr(native, "run_command", forbidden)
    assert cli.main(arguments(command)) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["frontend"]["reconciliation_status"] == "not-attempted"
    assert "actual operator approval" in result["error"]


@pytest.mark.parametrize("extra", [
    ["--worktree", ""], ["--creation", "\0"], ["--expected-revision", "-1"], ["--reason", "  "],
])
def test_invalid_inputs_do_not_discover(
    command: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], extra: list[str],
) -> None:
    calls = stub(monkeypatch, {}, {})
    assert cli.main(arguments(command, "--confirm", *extra)) == 1
    assert json.loads(capsys.readouterr().out)["frontend"]["reconciliation_status"] == "not-attempted"
    assert not calls


def test_missing_contract_refuses_without_dispatching(
    command: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    bad_discovery = {**discovery(), "creation_reconciliation_contract": "other"}
    calls = stub(monkeypatch, bad_discovery, receipt())
    assert cli.main(arguments(command, "--confirm")) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["frontend"]["reconciliation_status"] == "not-attempted"
    assert len(calls) == 1


def test_confirmed_reconciliation_dispatches_exact_arguments(
    command: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    calls = stub(monkeypatch, discovery(), receipt())
    assert cli.main(arguments(command, "--confirm")) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["frontend"]["reconciliation_status"] == "confirmed"
    assert payload["publication_outcome"] == "unknown"
    assert payload["creation_reconciled"] is True
    assert calls[1][1:3] == ["pr-reconcile-creation", WORKTREE]
    assert f"--creation={CREATION}" in calls[1]
    assert "--expected-revision=2" in calls[1]
    assert "--confirm" in calls[1]


def test_post_dispatch_error_reports_unknown_without_retry(
    command: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    calls = stub(monkeypatch, discovery(), subprocess.TimeoutExpired(["wt"], 90.0))
    assert cli.main(arguments(command, "--confirm")) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["frontend"]["reconciliation_status"] == "unknown"
    assert len(calls) == 2
