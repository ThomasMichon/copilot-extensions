"""Read-only operator audit over the admitted repository cache."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_pull_requests.repository_subscriptions import contract
from test_repository_reviewer import HEAD, OLD, observe, request, setup, verdict


def test_audit_reports_inventory_and_own_registrations_without_raw_ids(tmp_path: Path) -> None:
    selected = setup(tmp_path)
    store, identity, registry = selected[1], selected[2], selected[-1]
    observe(selected)
    mine = registry.execute(identity.key, "consumer", "subscribe",
                            {"request_id": "mine", "ttl": 60}, expires_at=10000)
    registry.execute(identity.key, "other", "subscribe",
                     {"request_id": "theirs", "ttl": 60}, expires_at=10000)
    before = store.path.read_bytes()

    result = request(selected, "audit")

    assert store.path.read_bytes() == before
    assert result["protocol"] == "agent-pull-requests.repository-audit/v1"
    assert result["inventory"]["outcome"] == "complete" and result["members"] == 1
    assert result["pull"] is None
    assert result["foreign_registrations"] == {"active": 1}
    [own] = result["registrations"]
    assert own["status"] == "active" and own["gap"] is False and own["pending"] == 0
    text = json.dumps(result)
    assert mine["subscription"]["registration_id"] not in text
    assert "mine" not in text and "theirs" not in text and "other" not in text


def test_audit_pull_record_and_reviewer_conclusion(tmp_path: Path) -> None:
    selected = setup(tmp_path)
    observe(selected, members=(7, 8))
    observe(selected, number=8, members=(7, 8), reviews=[verdict(commit_id=HEAD)])

    pending = request(selected, "audit", number=7, reviewer="reviewer")
    pull = pending["pull"]
    assert pull["outcome"] == "observed" and pull["member"] is True
    assert pull["facts"]["head_sha"] == HEAD and pull["facts"]["author"] == "author"
    assert pull["causes"]["candidate"]["since"] == 1000 and pull["causes"]["conflict"] is None
    [action] = pending["reviewer"]["next_actions"]
    assert (action["pr"], action["action"], action["actor_role"]) == (7, "initial_verdict", "reviewer")

    reviewed = request(selected, "audit", number=8, reviewer="reviewer")
    assert reviewed["pull"]["facts"]["reviews"] == [{
        "user": "reviewer", "state": "APPROVED", "commit_id": HEAD,
        "submitted_at": "1970-01-01T00:01:00Z", "dismissed": False,
    }]
    assert reviewed["reviewer"]["next_actions"] == []
    assert OLD not in json.dumps(reviewed)

    assert request(selected, "audit", number=99)["pull"] == {"number": 99, "outcome": "not_observed"}


def test_audit_refuses_reviewer_without_activity_or_number(tmp_path: Path) -> None:
    plain = setup(tmp_path / "plain", activity=False)
    observe(plain)
    assert request(plain, "audit", number=7)["pull"]["causes"] is None
    with pytest.raises(ValueError, match="selected activity"):
        request(plain, "audit", number=7, reviewer="reviewer")
    active = setup(tmp_path / "active")
    with pytest.raises(ValueError, match="pull number"):
        request(active, "audit", reviewer="reviewer")
    with pytest.raises(ValueError, match="invalid repository request fields"):
        request(active, "audit", after=1)


def test_contract_declares_audit_capability() -> None:
    assert contract()["audit"] == {
        "protocol": "agent-pull-requests.repository-audit/v1", "operation": "audit",
        "forge_reads": False, "effects": "none",
        "registrations": "own-consumer-opaque;foreign-counts", "response_bytes": 1_048_576,
    }
