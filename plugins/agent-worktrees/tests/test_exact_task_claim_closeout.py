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
    exact_task_claim_inventory,
    locks,
    resident_recovery,
    status_monitor_runtime,
    tracking,
    tracking_claim_write,
    tracking_claims,
    tracking_lifecycle,
    tracking_write,
)
from agent_worktrees import config as cfg
from agent_worktrees.tracking_claims import ResourceClaim

REF = "a" * 32 + ":1"


@pytest.fixture(autouse=True)
def isolate_inventory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cfg, "install_dir", lambda: tmp_path / "install")
    monkeypatch.setattr(cfg, "tracking_dir", lambda _project=None: tmp_path / "worktrees")
    monkeypatch.setattr(status_monitor_runtime, "_monitor_lock_path", lambda: tmp_path / "lock")
    monkeypatch.setattr(
        exact_task_claim_inventory, "_project_status",
        lambda: ({"test-chamber"}, frozenset({"test-chamber"})),
    )


def _record(tmp_path: Path, state: str = "active", *, worktree: str = "wt-A") -> Path:
    directory = tmp_path / "worktrees"
    directory.mkdir(exist_ok=True)
    checkout = tmp_path / worktree
    checkout.mkdir()
    record = tracking_lifecycle.create_new_record(
        worktree, f"worktree/{worktree}", str(checkout), "test-chamber", "example-machine",
        detect_platform(), directory,
    )
    tracking_claims.add_resource_claim(
        record, ResourceClaim(kind="task", ref=REF, state=state), save=False,
    )
    path = directory / f"{worktree}.yaml"
    tracking.save_record(record, path)
    return path


def test_owner_diagnostic_refuses_a_partly_readable_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    tdir = _record(tmp_path).parent
    other = tmp_path / "other" / "worktrees"
    other.parent.mkdir()
    other.mkdir()
    monkeypatch.setattr(
        exact_task_claim_inventory, "_project_status",
        lambda: ({"test-chamber", "other"}, frozenset({"test-chamber", "other"})),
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


def test_missing_adopted_ledger_is_not_known_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    existing = _record(tmp_path).parent
    missing = tmp_path / "other" / "worktrees"
    monkeypatch.setattr(
        cfg, "tracking_dir",
        lambda project=None: existing if project == "test-chamber" else missing,
    )
    adopted = {"test-chamber"}
    monkeypatch.setattr(
        exact_task_claim_inventory, "_project_status",
        lambda: ({"test-chamber", "other"}, frozenset(adopted)),
    )
    args = argparse.Namespace(json=True, require_complete=True, all_states=True)
    assert claims_owner.cmd_claims_owner(args, ["task", REF]) == 0
    assert json.loads(capfd.readouterr().out)["complete"] is True
    adopted.add("other")
    assert claims_owner.cmd_claims_owner(args, ["task", REF]) == 1
    assert json.loads(capfd.readouterr().out)["error"] == "inventory_unavailable"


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


def test_owner_write_refuses_a_second_claim_added_after_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _record(tmp_path)
    record = tracking.load_record(path)
    assert len(exact_task_claim_inventory.matching(REF)) == 1
    duplicate = _record(tmp_path, worktree="wt-B")
    monkeypatch.setattr(
        tracking_claim_write, "require_project_record_mutation", lambda _record: None,
    )
    result = tracking_claim_write.apply_claim_settle({
        "worktree_id": "wt-A", "yaml_path": str(path), "ref": REF, "disposition": "released",
        "expected_record_nonce": record.creation_nonce, "expected_kind": "task",
        "expected_claim_nonce": record.resources[0].claim_nonce,
        "release_if_held": True,
    })
    assert result["error"] == "rejected" and "no unique local owner" in result["message"]
    assert tracking.load_record(path).resources[0].state == "active"
    assert tracking.load_record(duplicate).resources[0].state == "active"


def test_conditional_release_stays_local_with_a_version_six_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _record(tmp_path)
    record = tracking.load_record(path)
    monkeypatch.setattr(
        tracking_claim_write, "require_project_record_mutation", lambda _record: None,
    )
    monkeypatch.setattr(claim_history, "record_event", lambda **_kwargs: None)
    monkeypatch.setattr(status_monitor_runtime, "_status_monitor_enabled", lambda: True)

    def forbidden_wake() -> bool:
        pytest.fail("dispatch tried to start another writer")

    monkeypatch.setattr(status_monitor_runtime, "_ensure_status_monitor", forbidden_wake)
    remote_calls: list[dict[str, Any]] = []

    def version_six_writer(_kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        remote_calls.append(payload)
        return {"ok": True, "via": "version-six"}

    ordinary = {
        "worktree_id": "wt-A", "yaml_path": str(path), "ref": REF, "disposition": "released",
    }
    conditional = {
        **ordinary, "expected_kind": "task", "expected_record_nonce": record.creation_nonce,
        "expected_claim_nonce": record.resources[0].claim_nonce, "release_if_held": True,
    }
    server = tracking_write.start_server(version_six_writer)
    server.start()
    try:
        lock_data = {
            **tracking_write.rendezvous_fields(server), "tracking_write_verbs": ["claim_settle"],
            "tracking_write_verb_versions": {"claim_settle": 6},
        }
        monkeypatch.setattr(locks, "read_lock", lambda _path: lock_data)
        assert resident_recovery.dispatch_claim("claim_settle", ordinary) == {
            "ok": True, "via": "version-six",
        }
        for pin in ("expected_record_nonce", "expected_claim_nonce"):
            result = resident_recovery.dispatch_claim(
                "claim_settle", {**conditional, pin: "stale"},
            )
            assert result["error"] == "rejected"
            assert tracking.load_record(path).resources[0].state == "active"
        malformed = resident_recovery.dispatch_claim(
            "claim_settle", {**conditional, "release_if_held": "true"},
        )
        assert malformed["error"] == "rejected"
        result = resident_recovery.dispatch_claim("claim_settle", conditional)
        assert result["error"] == "rejected" and "resident claim writer" in result["message"]
        assert tracking.load_record(path).resources[0].state == "active"
        assert remote_calls == [{"verb": "claim_settle", "args": ordinary}]
    finally:
        server.close()
