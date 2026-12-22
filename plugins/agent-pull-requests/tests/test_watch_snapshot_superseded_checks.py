"""Verify native snapshot check-omission and superseded-failure fields survive subscription delivery."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_pull_requests.watch_notification import event_payload
from agent_pull_requests.watch_provider import decode_snapshot


def _envelope(**extra: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "schema": "agent-worktrees.pr-snapshot",
        "version": 1,
        "repo": "owner/project",
        "pr": 7,
        "provider": "github",
        "pr_state": "open",
        "merged": False,
        "head_sha": "a" * 40,
        "base_ref": "dev",
        "mergeable": True,
        "checks_state": "success",
        "checks_complete": True,
        "check_failures": [],
        "check_failures_omitted": 2,
        "superseded_check_failures": [{
            "name": "source-attribution",
            "state": "failure",
            "source": "check-run",
            "url": "https://github.com/owner/project/actions/runs/44100/job/100",
            "description": "missing marker",
        }],
        "superseded_check_failures_omitted": 1,
        "title": "Update",
        "draft": False,
    }
    payload.update(extra)
    return payload


def test_subscription_notification_preserves_omission_and_superseded_failures() -> None:
    raw = _envelope()
    snap = decode_snapshot(raw, "owner/project", 7)
    assert snap.native_snapshot is not None
    assert snap.native_snapshot["check_failures_omitted"] == 2
    assert snap.native_snapshot["superseded_check_failures"] == raw["superseded_check_failures"]
    assert snap.native_snapshot["superseded_check_failures_omitted"] == 1

    event = SimpleNamespace(
        frozen_payload=None,
        subscriber=SimpleNamespace(subscriber_id="sub-1", pending=None),
        key=SimpleNamespace(repo="owner/project", number=7),
        transitions=("checks_succeeded",),
        timed_out=False,
        snapshot=snap,
    )
    notified = event_payload(event)
    assert notified["snapshot_protocol"] == "agent-worktrees.pr-snapshot/v1"
    delivered = notified["snapshot"]
    assert delivered["check_failures_omitted"] == 2
    assert delivered["superseded_check_failures"] == raw["superseded_check_failures"]
    assert delivered["superseded_check_failures_omitted"] == 1


@pytest.mark.parametrize("bad_field", [
    {"check_failures_omitted": -1},
    {"check_failures_omitted": True},
    {"superseded_check_failures": "invalid"},
    {"superseded_check_failures": ["not-a-dict"]},
    {"superseded_check_failures_omitted": -1},
    {"superseded_check_failures_omitted": False},
])
def test_decode_snapshot_rejects_malformed_superseded_or_omitted_fields(
    bad_field: dict[str, object],
) -> None:
    with pytest.raises(ValueError, match="invalid native snapshot details"):
        decode_snapshot(_envelope(**bad_field), "owner/project", 7)


def test_worktrees_snapshot_payload_round_trips_through_watch_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = Path(__file__).resolve().parents[3]
    monkeypatch.syspath_prepend(str(root / "plugins" / "agent-worktrees" / "src"))
    for source in (root / "libs").glob("*/src"):
        monkeypatch.syspath_prepend(str(source))
    from agent_worktrees.pr_checks import CheckFailure
    from agent_worktrees.pr_snapshot import PRSnapshot as WorktreesSnapshot
    from agent_worktrees.pr_snapshot_payload import snapshot_payload

    history = CheckFailure(
        "source-attribution", "failure", "check-run",
        "https://github.com/owner/project/actions/runs/44100/job/100", "missing marker",
    )
    wt_snap = WorktreesSnapshot(
        pr_state="open", merged=False, head_sha="a" * 40, base_ref="dev",
        mergeable=True, checks_state="success", checks_complete=True,
        check_failures=(), check_failures_omitted=3,
        superseded_check_failures=(history,), superseded_check_failures_omitted=2,
        title="Update", draft=False,
    )
    encoded = snapshot_payload(wt_snap, "owner/project", 7, "github", "https://api.github.com")
    decoded = decode_snapshot(encoded, "owner/project", 7)
    assert decoded.native_snapshot is not None
    assert decoded.native_snapshot["check_failures_omitted"] == 3
    assert decoded.native_snapshot["superseded_check_failures"] == [asdict(history)]
    assert decoded.native_snapshot["superseded_check_failures_omitted"] == 2
