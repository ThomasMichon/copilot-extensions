"""Fixture-only tests of strict owner evidence and conditional release."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from machine_transport import detect_platform

from agent_worktrees import (
    allocation_link_discovery,
    claim_history,
    claims_cli,
    claims_owner,
    derived_claims_cli,
    resident_recovery,
    tracking,
    tracking_claim_write,
    tracking_claims,
    tracking_lifecycle,
    tracking_write,
)
from agent_worktrees import config as cfg
from agent_worktrees.tracking_claims import ResourceClaim

REF = "fixture-task:1"


def _record(tmp_path: Path, state: str = "active") -> Path:
    directory = tmp_path / "worktrees"
    directory.mkdir()
    checkout = tmp_path / "wt-A"
    checkout.mkdir()
    record = tracking_lifecycle.create_new_record(
        "wt-A", "worktree/wt-A", str(checkout), "test-chamber", "example-machine",
        detect_platform(), directory,
    )
    tracking_claims.add_resource_claim(
        record, ResourceClaim(kind="task", ref=REF, state=state), save=False,
    )
    path = directory / "wt-A.yaml"
    tracking.save_record(record, path)
    return path


def test_owner_diagnostic_refuses_a_partly_readable_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    tdir = _record(tmp_path).parent
    other = tmp_path / "other-worktrees"
    other.mkdir()
    monkeypatch.setattr(
        allocation_link_discovery, "registered_projects", lambda: {"test-chamber", "other"},
    )
    monkeypatch.setattr(
        cfg, "tracking_dir", lambda project=None: tdir if project == "test-chamber" else other,
    )
    args = argparse.Namespace(json=True, require_complete=True, all_states=True)
    assert claims_owner.cmd_claims_owner(args, ["task", REF]) == 0
    observation = json.loads(capfd.readouterr().out)
    assert observation["complete"] is True
    assert [row["worktree_id"] for row in observation["owners"]] == ["wt-A"]
    (other / "bad.yaml").write_text("[broken", encoding="utf-8")
    assert claims_owner.cmd_claims_owner(args, ["task", REF]) != 0
    refused = json.loads(capfd.readouterr().out)
    assert "owners" not in refused and refused["error"] == "inventory_unavailable"
    opaque = yaml.safe_load((tdir / "wt-A.yaml").read_text(encoding="utf-8"))
    opaque["resources"] = {"unreadable-claim": True}
    (other / "bad.yaml").write_text(yaml.safe_dump(opaque), encoding="utf-8")
    [record] = allocation_link_discovery.current_records("other")
    assert record.resources[0].metadata_opaque
    assert claims_owner.cmd_claims_owner(args, ["task", REF]) != 0
    refused = json.loads(capfd.readouterr().out)
    assert refused["complete"] is False and "owners" not in refused


def test_incompatible_owner_and_release_flags_refuse_before_dispatch(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    def forbidden(*_args: object) -> Any:
        pytest.fail("conflicting disposition reached derived directory cleanup")

    monkeypatch.setattr(derived_claims_cli, "claims_settle_reclaim", forbidden)
    assert claims_cli.cmd_claims(argparse.Namespace(
        target=["settle", REF], reclaim=True, release_if_held=True, json=True,
    )) == 2
    assert "--release-if-held" in json.loads(capfd.readouterr().out)["error"]
    assert claims_cli.cmd_claims(argparse.Namespace(
        target=["find", "pr"], require_complete=True, json=True,
    )) == 2
    assert "--require-complete" in json.loads(capfd.readouterr().out)["error"]


@pytest.mark.parametrize("starting", ["active", "at-rest", "abandoned"])
def test_conditional_release_locks_the_pins_and_preserves_already_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, starting: str,
) -> None:
    path = _record(tmp_path, starting)
    record = tracking.load_record(path)
    monkeypatch.setattr(
        tracking_claim_write, "require_project_record_mutation", lambda _record: None,
    )
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(claim_history, "record_event", lambda **kw: calls.append(kw))
    args: dict[str, Any] = {
        "worktree_id": "wt-A", "yaml_path": str(path), "ref": REF, "disposition": "released",
        "expected_record_nonce": record.creation_nonce, "expected_kind": "task",
        "expected_claim_nonce": record.resources[0].claim_nonce,
        "release_if_held": True,
    }
    bad_pin = {**args, "expected_claim_nonce": "replacement"}
    assert tracking_claim_write.apply_claim_settle(bad_pin)["error"] == "rejected"
    assert tracking.load_record(path).resources[0].state == starting
    result = tracking_claim_write.apply_claim_settle(args)
    if starting == "abandoned":
        assert result["error"] == "rejected" and not calls
        return
    assert result["ok"] is True
    assert tracking_claim_write.apply_claim_settle(args)["skipped"] == "released"
    assert tracking.load_record(path).resources[0].state == "released"
    assert len(calls) == 1


def test_conditional_release_does_not_use_an_old_or_newly_started_writer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def attest_writer(verb: str, args: dict[str, Any], **transport: Any) -> dict[str, Any]:
        assert verb == "claim_settle"
        assert args["release_if_held"] is True
        assert transport["min_version"] == 7
        assert transport["ensure_monitor"] is None
        return {"error": "fixture writer unavailable"}

    monkeypatch.setattr(tracking_write, "dispatch", attest_writer)
    assert resident_recovery.dispatch_claim(
        "claim_settle", {"release_if_held": "true"},
    ).get("error") == "rejected"
    assert resident_recovery.dispatch_claim(
        "claim_settle", {"release_if_held": True},
    ) == {"error": "fixture writer unavailable"}
