"""The native reconciliation boundary never guesses support or repeats an effect."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from agent_procutil.owned_process import OwnedCleanupError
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


def test_dry_run_forwards_without_confirm_and_rejects_combined_flags(
    command: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    dry_payload = {
        "contract": native.CONTRACT,
        "worktree_id": WORKTREE,
        "pr_id": CREATION,
        "pr_revision": 2,
        "success": True,
        "dry_run": True,
        "would_reconcile": True,
        "already_reconciled": False,
        "state": "creating",
        "proposed_state": "abandoned",
        "publication_outcome": "unknown",
        "provider_closed": False,
        "claim_released": False,
    }
    calls = stub(monkeypatch, discovery(), dry_payload)
    assert cli.main(arguments(command, "--dry-run")) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["frontend"]["reconciliation_status"] == "dry-run"
    assert payload["dry_run"] is True and payload["would_reconcile"] is True
    assert "--dry-run" in calls[1] and "--confirm" not in calls[1]

    # Combining --dry-run and --confirm refuses before discovery.
    calls2 = stub(monkeypatch, discovery(), dry_payload)
    assert cli.main(arguments(command, "--dry-run", "--confirm")) == 1
    assert json.loads(capsys.readouterr().out)["frontend"]["reconciliation_status"] == "not-attempted"
    assert not calls2


def test_owned_cleanup_error_retries_and_propagates_exact_exception_if_unsettled(
    command: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    retried: list[float] = []

    class _FakeCleanupError(OwnedCleanupError):
        def __init__(self, *, succeed: bool) -> None:
            Exception.__init__(self, "child cleanup pending")
            self._succeed = succeed

        def retry_cleanup(self, *, deadline: float | None = None, **_kwargs: Any) -> None:
            retried.append(deadline if deadline is not None else -1.0)
            if not self._succeed:
                raise RuntimeError("still running")

    unsettled = _FakeCleanupError(succeed=False)
    stub(monkeypatch, discovery(), unsettled)
    with pytest.raises(OwnedCleanupError) as exc_info:
        cli.main(arguments(command, "--confirm"))
    assert exc_info.value is unsettled
    assert len(retried) == 1 and retried[0] > 0.0

    settled = _FakeCleanupError(succeed=True)
    stub(monkeypatch, discovery(), settled)
    assert cli.main(arguments(command, "--confirm")) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["frontend"]["reconciliation_status"] == "unknown"
    assert "delayed cleanup settled" in payload["error"]


def test_pushed_only_publication_outcome_confirmed_and_invalid_outcome_refused(
    command: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    pushed_dry = {
        "contract": native.CONTRACT,
        "worktree_id": WORKTREE,
        "pr_id": CREATION,
        "pr_revision": 2,
        "success": True,
        "dry_run": True,
        "would_reconcile": True,
        "already_reconciled": False,
        "state": "open",
        "proposed_state": "abandoned",
        "publication_outcome": "pushed-only",
        "remote_branch_preserved": True,
        "provider_closed": False,
        "claim_released": False,
    }
    stub(monkeypatch, discovery(), pushed_dry)
    assert cli.main(arguments(command, "--dry-run")) == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["frontend"]["reconciliation_status"] == "dry-run"
    assert dry_out["publication_outcome"] == "pushed-only"

    stub(monkeypatch, discovery(), receipt(publication_outcome="pushed-only", remote_branch_preserved=True))
    assert cli.main(arguments(command, "--confirm")) == 0
    confirm_out = json.loads(capsys.readouterr().out)
    assert confirm_out["frontend"]["reconciliation_status"] == "confirmed"
    assert confirm_out["publication_outcome"] == "pushed-only"

    absent_dry = {
        **pushed_dry,
        "state": "closed",
        "publication_outcome": "absent-head",
        "remote_branch_absent": True,
    }
    absent_dry.pop("remote_branch_preserved", None)
    absent_discovery = {
        **discovery(),
        "creation_reconciliation_outcomes": ["unknown", "pushed-only", "absent-head"],
    }
    calls_dry = stub(monkeypatch, absent_discovery, absent_dry)
    assert cli.main(arguments(command, "--dry-run")) == 0
    absent_dry_out = json.loads(capsys.readouterr().out)
    assert absent_dry_out["frontend"]["reconciliation_status"] == "dry-run"
    assert absent_dry_out["publication_outcome"] == "absent-head"
    assert "--allow-absent-head" in calls_dry[1]

    calls_confirm = stub(
        monkeypatch,
        absent_discovery,
        receipt(publication_outcome="absent-head", remote_branch_absent=True),
    )
    assert cli.main(arguments(command, "--confirm")) == 0
    absent_confirm_out = json.loads(capsys.readouterr().out)
    assert absent_confirm_out["frontend"]["reconciliation_status"] == "confirmed"
    assert absent_confirm_out["publication_outcome"] == "absent-head"
    assert "--allow-absent-head" in calls_confirm[1]

    # Mixed-version check: an older backend without creation_reconciliation_outcomes
    # must NOT receive --allow-absent-head, and an unexpected absent-head response is refused.
    legacy_calls = stub(
        monkeypatch,
        discovery(),
        receipt(publication_outcome="absent-head", remote_branch_absent=True),
    )
    assert cli.main(arguments(command, "--confirm")) == 1
    assert "--allow-absent-head" not in legacy_calls[1]
    assert json.loads(capsys.readouterr().out)["frontend"]["reconciliation_status"] == "unknown"

    stub(monkeypatch, discovery(), receipt(publication_outcome="fabricated-merge"))
    assert cli.main(arguments(command, "--confirm")) == 1
    bad_out = json.loads(capsys.readouterr().out)
    assert bad_out["frontend"]["reconciliation_status"] == "unknown"


def test_mixed_version_parser_and_handler_boundary_both_directions(
    command: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Exercise real argparse/handler dispatch for current-frontend/prior-backend,
    prior-frontend/current-backend, and negotiated current/current boundaries."""
    import argparse

    def make_backend_parser(*, supports_absent_head: bool) -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser(prog="agent-worktrees", exit_on_error=False)
        sub = parser.add_subparsers(dest="verb", required=True)
        p_status = sub.add_parser("pr-status")
        p_status.add_argument("worktree")
        p_status.add_argument("--all", action="store_true")
        p_status.add_argument("--no-live", action="store_true")
        p_status.add_argument("--json", action="store_true")
        p_rec = sub.add_parser("pr-reconcile-creation")
        p_rec.add_argument("worktree")
        p_rec.add_argument("--creation", required=True)
        p_rec.add_argument("--expected-revision", required=True, type=int)
        p_rec.add_argument("--reason", required=True)
        p_rec.add_argument("--confirm", action="store_true")
        p_rec.add_argument("--dry-run", action="store_true")
        p_rec.add_argument("--json", action="store_true")
        if supports_absent_head:
            p_rec.add_argument("--allow-absent-head", action="store_true")
        return parser

    def install_backend(*, backend_supports_absent_head: bool) -> list[bool]:
        ledger_mutated: list[bool] = []
        backend_parser = make_backend_parser(supports_absent_head=backend_supports_absent_head)

        def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            try:
                parsed = backend_parser.parse_args(argv[1:])
            except (SystemExit, argparse.ArgumentError) as exc:
                return subprocess.CompletedProcess(argv, 2, "", f"unrecognized arguments: {exc}")
            if parsed.verb == "pr-status":
                payload = discovery()
                if backend_supports_absent_head:
                    payload["creation_reconciliation_outcomes"] = ["unknown", "pushed-only", "absent-head"]
                return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")
            if parsed.verb == "pr-reconcile-creation":
                if not backend_supports_absent_head:
                    return subprocess.CompletedProcess(
                        argv, 1,
                        json.dumps({"success": False, "error": "closed absent-head not supported"}),
                        "",
                    )
                if not getattr(parsed, "allow_absent_head", False):
                    return subprocess.CompletedProcess(
                        argv, 1,
                        json.dumps({"success": False, "error": "requires --allow-absent-head"}),
                        "",
                    )
                ledger_mutated.append(True)
                return subprocess.CompletedProcess(
                    argv, 0,
                    json.dumps(receipt(publication_outcome="absent-head", remote_branch_absent=True)),
                    "",
                )
            raise AssertionError(f"unexpected verb: {argv}")

        monkeypatch.setattr(native, "run_command", fake_run)
        return ledger_mutated

    # 1. Current frontend + prior backend: frontend omits --allow-absent-head so prior parser accepts argv
    #    and refuses cleanly without mutating the ledger.
    mutated_prior = install_backend(backend_supports_absent_head=False)
    assert cli.main(arguments(command, "--confirm")) == 1
    out_prior = json.loads(capsys.readouterr().out)
    assert out_prior["frontend"]["reconciliation_status"] == "unknown"
    assert mutated_prior == []

    # 2. Prior frontend + current backend: omitting --allow-absent-head is refused by current backend handler
    #    with zero ledger mutation.
    mutated_old_fe = install_backend(backend_supports_absent_head=True)
    monkeypatch.setattr(native, "_supports_absent_head", lambda _body: False)
    assert cli.main(arguments(command, "--confirm")) == 1
    out_old_fe = json.loads(capsys.readouterr().out)
    assert "--allow-absent-head" in out_old_fe.get("error", "")
    assert mutated_old_fe == []

    # 3. Current frontend + current backend: advertised capability forwards --allow-absent-head through
    #    both parsers and confirms retirement.
    monkeypatch.setattr(
        native,
        "_supports_absent_head",
        lambda body: isinstance(body, dict) and "absent-head" in (body.get("creation_reconciliation_outcomes") or []),
    )
    mutated_cur = install_backend(backend_supports_absent_head=True)
    assert cli.main(arguments(command, "--confirm")) == 0
    out_cur = json.loads(capsys.readouterr().out)
    assert out_cur["frontend"]["reconciliation_status"] == "confirmed"
    assert out_cur["publication_outcome"] == "absent-head"
    assert mutated_cur == [True]
