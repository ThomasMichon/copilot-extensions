"""Tests for periodic re-check interval, built-in legit-blocking checks, and emitter wake filters."""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from typing import Any, cast

import pytest

from agent_dispatch.client import DispatchClient
from agent_dispatch.pr_reviewer_loops import synthesize_pr_service_reviewer_loop
from agent_dispatch.queue_records import SpawnReservation
from agent_dispatch.registrar import load_declaration
from agent_dispatch.registrar_reconcile import declaration_to_spec
from agent_dispatch.registrations import RegistrationKind, validate_registration
from agent_dispatch.supervise_registration_cli import parse_supervisor_arguments
from agent_dispatch.supervisor import Supervisor
from agent_dispatch.supervisor_registration import _lane_flags
from agent_dispatch.wake_filter import (
    WakeDecision,
    legitimate_blocking_reason,
    make_command_wake_filter,
    validate_idle_nudge_interval,
)
from tests._helpers import TEST_REPO
from tests.test_supervisor import OwnerResultQueue, QueueBackedClient


def _started_idle_task(
    tmp_path: Path, *, labels: list[str] | None = None
) -> tuple[OwnerResultQueue, DispatchClient, Any, SpawnReservation]:
    queue = OwnerResultQueue(tmp_path / "tasks.db")
    client = cast(DispatchClient, QueueBackedClient(queue))
    task = queue.create("PR review", labels=labels or ["review"])
    res, _ = queue.reserve_spawn(task.id)
    queue.record_spawn(
        res.key,
        session_handle="local-body:sess-1",
        worktree="wt-1",
        startup_complete=True,
        startup_revision=res.startup_revision,
    )
    queue.claim_one("host/wt-1", task_id=task.id)
    queue.start(task.id, "host/wt-1")
    loaded = queue.get_reservation(res.key)
    assert loaded is not None
    return queue, client, task, loaded


def test_legitimate_blocking_reason_detects_obvious_waiting_states() -> None:
    assert legitimate_blocking_reason({"status": "started"}) is None
    assert legitimate_blocking_reason({"status": "started", "awaiting_steer": True}) == "awaiting_steer"
    assert (
        legitimate_blocking_reason(
            {"status": "started", "awaiting_steer": True, "resume_requested": True}
        )
        is None
    )
    assert legitimate_blocking_reason({"status": "started", "hold_reason": "paused"}) == "held"
    assert legitimate_blocking_reason({"status": "submitted"}) == "awaiting_verification"
    assert legitimate_blocking_reason({"status": "suspended"}) == "suspended"
    assert (
        legitimate_blocking_reason(
            {"status": "started", "card": {"kind": "request_input"}}
        )
        == "pending_steering_card"
    )
    assert (
        legitimate_blocking_reason(
            {"status": "started", "card": {"kind": "request_input", "answered_at": 1234.0}}
        )
        is None
    )


def test_nudge_skips_awaiting_steer_without_exempt_label(tmp_path: Path) -> None:
    queue, client, task, _res = _started_idle_task(tmp_path)
    queue.set_card(
        task.id,
        "host/wt-1",
        card={
            "kind": "request_input",
            "summary": "Approve PR vote?",
            "fields": [{"name": "decision", "label": "Decision", "type": "text"}],
        },
    )
    nudges: list[tuple[str, dict[str, Any]]] = []

    def record_nudge(target: str, payload: dict[str, Any]) -> bool:
        nudges.append((target, payload))
        return True

    sup = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("no spawn"),
        repo=TEST_REPO,
        labels=["review"],
        local_body_activity_fn=lambda _sid: "IDLE",
        idle_nudge_fn=record_nudge,
    )
    assert sup.nudge_idle_headless_tasks(now=1000.0) == 0
    assert nudges == []


def test_wake_filter_suppresses_or_customizes_and_respects_interval(tmp_path: Path) -> None:
    queue, client, task, _res = _started_idle_task(tmp_path)
    decisions = iter(
        [
            WakeDecision(wake=False, reason="pr-waiting-on-author"),
            WakeDecision(wake=True, reason="new-commits", message="New commits pushed; re-review."),
        ]
    )
    seen_filters: list[tuple[str, str]] = []
    nudges: list[tuple[str, dict[str, Any]]] = []

    def fake_filter(t: dict[str, Any], r: dict[str, Any]) -> WakeDecision:
        seen_filters.append((str(t["id"]), str(r["key"])))
        return next(decisions)

    def record_nudge(target: str, payload: dict[str, Any]) -> bool:
        nudges.append((target, payload))
        return True

    sup = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("no spawn"),
        repo=TEST_REPO,
        labels=["review"],
        idle_nudge_interval=300.0,
        wake_filter_fn=fake_filter,
        local_body_activity_fn=lambda _sid: "IDLE",
        idle_nudge_fn=record_nudge,
    )
    # First interval: filter suppresses wake and records cooldown.
    assert sup.nudge_idle_headless_tasks(now=1000.0) == 0
    assert len(seen_filters) == 1
    assert nudges == []

    # Within 300s interval: filter is not called again.
    assert sup.nudge_idle_headless_tasks(now=1200.0) == 0
    assert len(seen_filters) == 1

    # After 300s interval: filter approves with custom reminder message.
    assert sup.nudge_idle_headless_tasks(now=1305.0) == 1
    assert len(seen_filters) == 2
    assert len(nudges) == 1
    assert nudges[0][1]["_idle_message"] == "New commits pushed; re-review."


def test_command_wake_filter_subprocess_and_error_handling(tmp_path: Path) -> None:
    script = tmp_path / "filter.py"
    script.write_text(
        "import json, sys\n"
        "req = json.load(sys.stdin)\n"
        "if req['task']['id'] == 'skip':\n"
        "    print(json.dumps({'wake': False, 'reason': 'pr-reviewed'}))\n"
        "else:\n"
        "    print(json.dumps({'wake': True, 'reason': 'pending', 'message': 'Check PR updates'}))\n",
        encoding="utf-8",
    )
    fn = make_command_wake_filter([sys.executable, str(script)])
    skip = fn({"id": "skip", "title": "PR #1"}, {"key": "r1"})
    assert skip == WakeDecision(wake=False, reason="pr-reviewed", message=None)
    wake = fn({"id": "go", "title": "PR #2"}, {"key": "r2"})
    assert wake == WakeDecision(wake=True, reason="pending", message="Check PR updates")

    bad_fn = make_command_wake_filter([sys.executable, "-c", "import sys; sys.exit(2)"])
    failed = bad_fn({"id": "go", "title": "PR #2"}, {"key": "r2"})
    assert failed.wake is False
    assert failed.reason == "wake_filter_nonzero_exit"


def test_registrar_and_pr_service_loop_wire_wake_filter_and_interval() -> None:
    merged = synthesize_pr_service_reviewer_loop(
        {
            "name": "review-pr",
            "repo": "example.com/org/repo",
            "task_label": "review-pr",
            "pr_service": {"target": "pr-target", "reviewer": "rev-1"},
            "emitter": {
                "wake_filter": ["python", "-m", "my_filter"],
            },
            "pool": {
                "body": {
                    "type": "headless",
                    "agent": "worker-host",
                    "idle_nudge_interval": 300,
                }
            },
        }
    )
    assert merged["pool"]["body"]["wake_filter"] == ["python", "-m", "my_filter"]
    assert "wake_filter" not in merged["emitter"]

    decl = load_declaration(
        {
            "name": "review-pr",
            "labels": ["review-pr"],
            "repos": "example.com/org/repo",
            "body": merged["pool"]["body"],
        }
    )
    assert decl.body.idle_nudge_interval == 300.0
    assert decl.body.wake_filter == ("python", "-m", "my_filter")

    argv = decl.to_supervise_args()
    parsed = parse_supervisor_arguments(argv)
    assert parsed.idle_nudge_interval == 300.0
    assert json.loads(parsed.wake_filter_command) == ["python", "-m", "my_filter"]

    spec = declaration_to_spec(decl)
    validate_registration(RegistrationKind.SUPERVISED_LANE, spec)
    flags = _lane_flags(spec)
    assert "--idle-nudge-interval" in flags
    assert "--wake-filter-command" in flags


@pytest.mark.parametrize("bad", [0.0, -5.0, math.nan, math.inf, -math.inf])
def test_invalid_idle_nudge_interval_rejected(bad: float, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="finite number >= 1"):
        validate_idle_nudge_interval(bad)
    queue = OwnerResultQueue(tmp_path / "tasks.db")
    client = cast(DispatchClient, QueueBackedClient(queue))
    with pytest.raises(ValueError, match="finite number >= 1"):
        Supervisor(client, spawn_fn=lambda _: pytest.fail("no spawn"), idle_nudge_interval=bad)


def test_slow_wake_filter_respects_cycle_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = OwnerResultQueue(tmp_path / "tasks.db")
    client = cast(DispatchClient, QueueBackedClient(queue))
    for i in range(3):
        task = queue.create(f"PR review {i}", labels=["review"])
        res, _ = queue.reserve_spawn(task.id)
        queue.record_spawn(
            res.key,
            session_handle=f"local-body:sess-{i}",
            worktree=f"wt-{i}",
            startup_complete=True,
            startup_revision=res.startup_revision,
        )
        queue.claim_one(f"host/wt-{i}", task_id=task.id)
        queue.start(task.id, f"host/wt-{i}")

    clock = [0.0]

    def fake_monotonic() -> float:
        return clock[0]

    monkeypatch.setattr("agent_dispatch.idle_confirm.time.monotonic", fake_monotonic)
    evaluated: list[str] = []

    def slow_filter(task: dict[str, Any], _res: dict[str, Any]) -> WakeDecision:
        evaluated.append(str(task["id"]))
        clock[0] += 10.0  # Simulate slow external check
        return WakeDecision(wake=False, reason="waiting")

    sup = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("no spawn"),
        repo=TEST_REPO,
        labels=["review"],
        wake_filter_fn=slow_filter,
        local_body_activity_fn=lambda _sid: "IDLE",
    )
    setattr(sup, "wake_filter_cycle_budget", 15.0)
    assert sup.nudge_idle_headless_tasks(now=1000.0) == 0
    # After 2 filters (20s >= 15s budget), the 3rd task is deferred to the next cycle.
    assert len(evaluated) == 2

    # Next cycle prioritizes the deferred 3rd task first (no starvation).
    assert sup.nudge_idle_headless_tasks(now=1005.0) == 0
    assert len(set(evaluated)) == 3


def test_wake_filter_retains_owned_cleanup_error_and_settles_before_relaunch(
    tmp_path: Path,
) -> None:
    from agent_procutil.owned_process import OwnedCleanupError

    _queue, client, _task, _res = _started_idle_task(tmp_path)
    retry_outcomes = iter([False, True])
    retry_calls: list[float] = []

    def retry_fn(deadline: float) -> None:
        retry_calls.append(deadline)
        if not next(retry_outcomes):
            raise TimeoutError("still terminating")

    retained_err = OwnedCleanupError(
        None,
        phase="terminate",
        cause=RuntimeError("job cleanup unresolved"),
        cleanup_retry=retry_fn,
    )
    filter_calls = [0]

    def flaky_filter(_t: dict[str, Any], _r: dict[str, Any]) -> WakeDecision:
        filter_calls[0] += 1
        if filter_calls[0] == 1:
            raise retained_err
        return WakeDecision(wake=False, reason="ok")

    sup = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("no spawn"),
        repo=TEST_REPO,
        labels=["review"],
        wake_filter_fn=flaky_filter,
        local_body_activity_fn=lambda _sid: "IDLE",
    )
    # Cycle 1: filter raises OwnedCleanupError -> retained on supervisor.
    assert sup.nudge_idle_headless_tasks(now=1000.0) == 0
    assert filter_calls[0] == 1
    assert getattr(sup, "_pending_wake_filter_cleanup", None) is retained_err

    # Cycle 2: retry_cleanup fails -> NO new filter launch while unsettled.
    assert sup.nudge_idle_headless_tasks(now=1010.0) == 0
    assert len(retry_calls) == 1
    assert filter_calls[0] == 1
    assert getattr(sup, "_pending_wake_filter_cleanup", None) is retained_err

    # Cycle 3: retry_cleanup succeeds -> custody clears and filter launches again.
    assert sup.nudge_idle_headless_tasks(now=1020.0) == 0
    assert len(retry_calls) == 2
    assert getattr(sup, "_pending_wake_filter_cleanup", None) is None
    assert filter_calls[0] == 2


def test_failed_nudge_still_records_filter_timestamp_for_fair_ordering(tmp_path: Path) -> None:
    _queue, client, task, _res = _started_idle_task(tmp_path)
    sup = Supervisor(
        client,
        spawn_fn=lambda _: pytest.fail("no spawn"),
        repo=TEST_REPO,
        labels=["review"],
        wake_filter_fn=lambda _t, _r: WakeDecision(wake=True, reason="pending"),
        local_body_activity_fn=lambda _sid: "IDLE",
        idle_nudge_fn=lambda _target, _payload: False,
    )
    assert sup.nudge_idle_headless_tasks(now=1000.0) == 0
    assert sup._last_idle_nudge.get(task.id) == 1000.0


def test_mixed_v2_reconciler_refuses_wake_options_when_retained_v2_work_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import argparse
    from agent_dispatch.core_v2.lane_runner import mixed_v2_reconciler

    monkeypatch.setattr("agent_dispatch.core_v2.lane_runner.has_retained_v2_work", lambda *_a, **_k: True)
    args = argparse.Namespace(
        url=None,
        shared=False,
        local=True,
        label=["review"],
        wake_filter_command='["python","-c","pass"]',
        idle_nudge_interval=None,
    )
    with pytest.raises(ValueError, match="retained V2 work"):
        with mixed_v2_reconciler(args, repo=TEST_REPO, db_path=tmp_path / "tasks.db", machine="host-a"):
            pass
