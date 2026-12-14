"""Focused tests for master_emitter_lifecycle (--check-retained and evaluate-reviewer)."""

from __future__ import annotations

import argparse
import io
import json
from typing import Any

import pytest

from agent_pull_requests.master_cli import add_parser, run_master_command
from agent_pull_requests.master_emitter_lifecycle import (
    ReviewerLifecycleScope,
    check_retained_tasks,
    evaluate_reviewer_event,
)
from agent_pull_requests.master_federation import MasterUnavailableError

_IDENTITY = {
    "namespace": "ns-1",
    "provider": "gitea",
    "endpoint": "https://forge.example",
    "account": "bot-reviewer",
    "repo": "owner/project",
}


def _payload(pr: int, *, reviewer: str = "bot-reviewer", identity: dict[str, str] | None = None) -> str:
    return json.dumps(
        {
            "kind": "pr-reviewer-action",
            "version": 1,
            "identity": identity or _IDENTITY,
            "reviewer": reviewer,
            "pr_number": pr,
            "action": "initial_verdict",
            "reason": "author_create",
            "candidate": {"head": "a" * 40, "base": "b" * 40},
            "cause": {"event_id": "ev-1", "since": 1000},
            "observed_at": 1000,
            "expires_at": 2800,
        }
    )


class _FakeSource:
    def __init__(
        self,
        pulls: dict[int, dict[str, Any]],
        *,
        outcome: str = "complete",
        observed_at: int = 1000,
        identity: dict[str, str] | None = None,
        fail: bool = False,
    ) -> None:
        self.pulls = pulls
        self.outcome = outcome
        self.observed_at = observed_at
        self.identity = identity or _IDENTITY
        self.fail = fail
        self.calls: list[int] = []

    def query(self, target: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self.fail:
            raise MasterUnavailableError("master_unreachable")
        num = int(payload["number"])
        self.calls.append(num)
        entry = self.pulls.get(num)
        return {
            "identity": self.identity,
            "inventory": {"outcome": self.outcome, "observed_at": self.observed_at, "pages": 1},
            "pulls": [entry] if entry is not None else [],
        }


def _scope() -> ReviewerLifecycleScope:
    return ReviewerLifecycleScope(
        target="project",
        reviewer="bot-reviewer",
        max_age_seconds=1800,
        expected_repo="owner/project",
        expected_provider="gitea",
        expected_endpoint="https://forge.example",
        expected_account="bot-reviewer",
    )


def test_check_retained_tasks_classifies_open_merged_closed_missing_and_mismatched() -> None:
    source = _FakeSource(
        {
            10: {"number": 10, "observed_at": 1500, "facts": {"pr_state": "open", "merged": False}},
            11: {"number": 11, "observed_at": 1500, "facts": {"pr_state": "closed", "merged": True}},
            12: {"number": 12, "observed_at": 1500, "facts": {"pr_state": "closed", "merged": False}},
        },
        observed_at=1500,
    )
    req = {
        "version": 1,
        "tasks": [
            {"snapshot": {"task_id": "t-open", "payload_inline": _payload(10)}},
            {"snapshot": {"task_id": "t-open-dup", "payload_inline": _payload(10)}},
            {"snapshot": {"task_id": "t-merged", "payload_inline": _payload(11)}},
            {"snapshot": {"task_id": "t-closed", "payload_inline": _payload(12)}},
            {"snapshot": {"task_id": "t-missing", "payload_inline": _payload(99)}},
            {"snapshot": {"task_id": "t-wrong-rev", "payload_inline": _payload(10, reviewer="other")}},
            {"snapshot": {"task_id": "t-bad-json", "payload_inline": "{not-json"}},
        ],
    }
    res = check_retained_tasks(source, _scope(), req, clock=lambda: 1600.0)
    assert res["version"] == 1
    by_id = {row["task_id"]: row for row in res["observations"]}
    assert by_id["t-open"]["verdict"] == "needed"
    assert by_id["t-open-dup"]["verdict"] == "needed"
    assert by_id["t-merged"]["verdict"] == "obsolete"
    assert by_id["t-closed"]["verdict"] == "obsolete"
    assert by_id["t-missing"]["verdict"] == "unknown"
    assert by_id["t-wrong-rev"]["verdict"] == "unknown"
    assert by_id["t-bad-json"]["verdict"] == "unknown"
    # Deduplicated query for PR #10 across t-open and t-open-dup.
    assert source.calls.count(10) == 1


@pytest.mark.parametrize(
    ("kwargs", "now"),
    [
        ({"outcome": "unavailable", "observed_at": 1500}, 1600.0),
        ({"outcome": "complete", "observed_at": 100}, 5000.0),
        ({"fail": True}, 1600.0),
    ],
)
def test_check_retained_tasks_fails_closed_to_unknown(
    kwargs: dict[str, Any], now: float,
) -> None:
    source = _FakeSource(
        {10: {"number": 10, "observed_at": 1500, "facts": {"pr_state": "closed", "merged": True}}},
        **kwargs,
    )
    req = {"version": 1, "tasks": [{"snapshot": {"task_id": "t-1", "payload_inline": _payload(10)}}]}
    res = check_retained_tasks(source, _scope(), req, clock=lambda: now)
    assert res["observations"][0]["verdict"] == "unknown"


@pytest.mark.parametrize(
    ("entry", "expected_verdict", "expected_decision"),
    [
        # Fresh inventory + errored PR entry -> fail closed even if cached facts say closed/merged.
        (
            {"number": 20, "observed_at": 1550, "error": "refresh_failed", "facts": {"pr_state": "closed", "merged": False}},
            "unknown",
            "noop",
        ),
        # Fresh inventory + stale closed-unmerged PR (could have reopened) -> fail closed.
        (
            {"number": 20, "observed_at": 100, "facts": {"pr_state": "closed", "merged": False}},
            "unknown",
            "noop",
        ),
        # Fresh inventory + missing per-PR observed_at on open PR -> fail closed.
        (
            {"number": 20, "facts": {"pr_state": "open", "merged": False}},
            "unknown",
            "noop",
        ),
        # Fresh inventory + merged PR with old observed_at -> irreversibly terminal.
        (
            {"number": 20, "observed_at": 100, "facts": {"pr_state": "closed", "merged": True}},
            "obsolete",
            "confirm",
        ),
    ],
)
def test_fresh_inventory_rejects_errored_or_stale_non_merged_pr_facts(
    entry: dict[str, Any], expected_verdict: str, expected_decision: str,
) -> None:
    source = _FakeSource({20: entry}, observed_at=2500)
    req = {"version": 1, "tasks": [{"snapshot": {"task_id": "t-20", "payload_inline": _payload(20)}}]}
    res = check_retained_tasks(source, _scope(), req, clock=lambda: 2600.0)
    assert res["observations"][0]["verdict"] == expected_verdict
    event = {"type": "task.submitted", "task": {"id": "t-20", "payload_inline": _payload(20)}}
    assert evaluate_reviewer_event(source, _scope(), event, clock=lambda: 2600.0)["decision"] == expected_decision


@pytest.mark.parametrize(
    ("facts", "expected"),
    [
        ({"pr_state": "closed", "merged": True}, "confirm"),
        ({"pr_state": "closed", "merged": False}, "abandon"),
        ({"pr_state": "open", "merged": False}, "reject"),
    ],
)
def test_evaluate_reviewer_event_decisions(facts: dict[str, Any], expected: str) -> None:
    source = _FakeSource({42: {"number": 42, "observed_at": 1500, "facts": facts}}, observed_at=1500)
    event = {"type": "task.submitted", "task": {"id": "t-42", "payload_inline": _payload(42)}}
    decision = evaluate_reviewer_event(source, _scope(), event, clock=lambda: 1600.0)
    assert decision["decision"] == expected
    assert "owner/project#42" in decision["reason"]


def test_evaluate_reviewer_event_fails_closed_on_stale_or_unreachable() -> None:
    stale = _FakeSource(
        {42: {"number": 42, "observed_at": 100, "facts": {"pr_state": "closed", "merged": True}}},
        observed_at=100,
    )
    event = {"type": "task.submitted", "task": {"id": "t-42", "payload_inline": _payload(42)}}
    assert evaluate_reviewer_event(stale, _scope(), event, clock=lambda: 5000.0)["decision"] == "noop"

    down = _FakeSource({}, fail=True)
    assert evaluate_reviewer_event(down, _scope(), event, clock=lambda: 1600.0)["decision"] == "noop"


def test_master_cli_capabilities_check_retained_and_evaluate_reviewer_round_trip(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    import time

    now = int(time.time())
    fake = _FakeSource(
        {7: {"number": 7, "observed_at": now, "facts": {"pr_state": "closed", "merged": True}}},
        observed_at=now,
    )
    monkeypatch.setattr("agent_pull_requests.master_cli._require_client", lambda *_a, **_kw: fake)

    parser = argparse.ArgumentParser()
    add_parser(parser.add_subparsers(dest="cmd", required=True))

    # 0. Offline master capabilities --json (does not require master.json)
    args_caps = parser.parse_args(["master", "capabilities", "--json"])
    assert run_master_command(args_caps) == 0
    out_caps = json.loads(capsys.readouterr().out)
    assert out_caps["schema"] == "agent-pull-requests.master-cli-capabilities"
    assert out_caps["version"] == 1
    assert {
        "emit-reviewer/v1",
        "emit-reviewer-check-retained/v1",
        "emit-reviewer-steer-retained/v1",
        "evaluate-reviewer/v1",
    } <= set(out_caps["capabilities"])

    # 1. --check-retained via stdin/stdout
    args_rel = parser.parse_args(
        [
            "master",
            "emit-reviewer",
            "--check-retained",
            "--target",
            "project",
            "--reviewer",
            "bot-reviewer",
            "--provider",
            "gitea",
            "--endpoint",
            "https://forge.example",
            "--repo",
            "owner/project",
        ]
    )
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(json.dumps({"version": 1, "tasks": [{"snapshot": {"task_id": "t7", "payload_inline": _payload(7)}}]})),
    )
    assert run_master_command(args_rel) == 0
    out_rel = json.loads(capsys.readouterr().out)
    assert out_rel["version"] == 1
    assert out_rel["observations"][0]["verdict"] == "obsolete"

    # 2. evaluate-reviewer via stdin/stdout
    args_eval = parser.parse_args(
        [
            "master",
            "evaluate-reviewer",
            "--target",
            "project",
            "--reviewer",
            "bot-reviewer",
            "--provider",
            "gitea",
            "--endpoint",
            "https://forge.example",
            "--repo",
            "owner/project",
        ]
    )
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(json.dumps({"type": "task.submitted", "task": {"id": "t7", "payload_inline": _payload(7)}})),
    )
    assert run_master_command(args_eval) == 0
    out_eval = json.loads(capsys.readouterr().out)
    assert out_eval["decision"] == "confirm"
