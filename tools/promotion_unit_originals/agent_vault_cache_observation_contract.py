"""Actor-free admission of the actual observation presentation contract."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType


def owner() -> ModuleType:
    path = (
        Path(__file__).resolve().parents[2]
        / "plugins/agent-vault/src/agent_vault/cache_observation_contract.py"
    )
    spec = importlib.util.spec_from_file_location("unit_vault_observation_contract", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_boolean_or_effectful_peer_advertisement_cannot_enable_observation() -> None:
    contract = owner()
    receiver = "1" * 32
    metadata = contract.describe(receiver)
    health = {"ok": True, "accepting_work": True, "cache_observation": metadata}
    assert contract.supported(health) == receiver
    for key, value in (("version", True), ("max_targets", True), ("protected_state_effects", "maintenance")):
        changed = {**health, "cache_observation": {**metadata, key: value}}
        assert contract.supported(changed) is None
    assert contract.supported({"ok": True, "accepting_work": True}) is None


def test_unknown_predicates_and_untrusted_output_do_not_become_negative_evidence() -> None:
    contract = owner()
    snapshot = contract.empty_snapshot(1)
    assert contract.valid_snapshot(snapshot, 1)
    assert snapshot["targets"][0]["blocked"] is None
    snapshot["targets"][0]["blocked"] = False
    assert contract.valid_snapshot(snapshot, 1)
    snapshot["targets"][0]["value"] = "synthetic-secret"
    assert not contract.valid_snapshot(snapshot, 1)
    del snapshot["targets"][0]["value"]
    snapshot["primary"]["state"] = ["synthetic-private-diagnostic"]
    assert not contract.valid_snapshot(snapshot, 1)


def test_incomplete_or_unbound_snapshot_never_claims_qualification() -> None:
    contract = owner()
    snapshot = contract.empty_snapshot(0)
    snapshot.update(state="inspected", complete=True)
    assert not contract.valid_snapshot(snapshot, 0)
    snapshot["selection"].update(
        identity="a" * 64, recovery="inactive", coordination="not-required",
    )
    snapshot["primary"].update(state="readable", protection="fernet")
    snapshot["key"].update(state="present", envelope="bare", rewrap_on_write=True)
    snapshot["replica"]["state"] = "absent"
    snapshot["revocations"].update(state="missing", bytes=0, fence_count=0)
    assert contract.valid_snapshot(snapshot, 0)
    snapshot["selection"]["identity"] = None
    assert not contract.valid_snapshot(snapshot, 0)
    snapshot["selection"]["identity"] = "synthetic-private-path"
    assert not contract.valid_snapshot(snapshot, 0)
