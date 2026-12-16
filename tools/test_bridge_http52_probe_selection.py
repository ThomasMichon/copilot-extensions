"""Live capture and retained packet validation keep separate probe identities."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import agent_bridge_contract_registry as registry_codec
import bridge_http52_evidence as evidence
import bridge_http_retained_evidence as common


def test_original_checkpoint_keeps_its_probe_map_when_live_selection_changes() -> None:
    packet = {"captured_from": {"commit": "e1857617f2581808e95450c10d8e1d97f99494e4"}}
    with patch.dict(evidence.PROBES, {"new_live_probe": 9}):
        with patch.object(common, "validate") as validate:
            evidence.validate(Path("."), {}, {evidence.PRIMARY: ("unused", packet)}, [])
    spec = validate.call_args.args[0]
    assert evidence.digest(evidence.encode(spec.probes)) == (
        "06b0c7ca0e3be5d187d9378b04d4f12c7f8373d3bdb3c0d177fc9f9c58c92c6a"
    )
    assert "new_live_probe" not in spec.probes
    assert spec.probes["test_unclaimed_timeout_withdraws_and_missing_required_field_refuses"] == 1
    assert "test_wait_timeout_keeps_answer_queued_and_missing_required_field_refuses" not in spec.probes


def test_on_disk_packet_matches_the_probe_map_for_its_checkpoint() -> None:
    root = Path(__file__).resolve().parents[1]
    packet = json.loads((root / evidence.PRIMARY).read_bytes())
    with patch.object(common, "validate") as validate:
        evidence.validate(root, {}, {evidence.PRIMARY: ("unused", packet)}, [])
    spec = validate.call_args.args[0]
    assert spec.probes == packet["checked_probes"]


def test_later_capture_uses_new_cases_without_accepting_old_packet_identity() -> None:
    packet: dict[str, Any] = {"captured_from": {"commit": "f" * 40}}
    with patch.object(common, "validate") as validate:
        evidence.validate(Path("."), {}, {evidence.PRIMARY: ("unused", packet)}, [])
    spec = validate.call_args.args[0]
    assert spec is evidence.SPEC
    assert spec.probes["test_wait_timeout_keeps_answer_queued_and_missing_required_field_refuses"] == 1
    assert spec.probes["test_accepted_answer_survives_registration_cleanup_and_database_reopen"] == 4
    assert spec.probes["test_inspection_expires_only_overdue_unclaimed_answers"] == 3
    assert "test_unclaimed_timeout_withdraws_and_missing_required_field_refuses" not in spec.probes


@pytest.mark.parametrize("captured", [None, [], ["not-provenance"], "not-provenance"])
def test_malformed_provenance_reaches_shared_validation(captured: object) -> None:
    packet = {"captured_from": captured}
    errors: list[str] = []
    with patch.object(common, "validate") as validate:
        evidence.validate(Path("."), {}, {evidence.PRIMARY: ("unused", packet)}, errors)
    assert validate.call_args.args[0] is evidence.SPEC
    assert validate.call_args.args[4] is errors


@pytest.mark.parametrize("count", [True, 1.0, None, "1"])
def test_probe_count_json_types_cannot_impersonate_integer_evidence(count: object) -> None:
    packet = {
        "captured_from": {"commit": "e1857617f2581808e95450c10d8e1d97f99494e4"},
        "checked_probes": {"probe": count},
    }
    errors: list[str] = []
    evidence.validate(Path("."), {}, {evidence.PRIMARY: ("unused", packet)}, errors)
    assert errors == ["HTTP-52 execution closure: HTTP-52 invalid checked-probe JSON types"]


@pytest.mark.parametrize("count", [True, 1.0, None, "1"])
def test_export_validation_rejects_coerced_probe_counts(count: object) -> None:
    registry = {
        "contracts": [{
            "id": "agent-bridge.http-wire", "source_paths": [],
            "fixtures": [], "provenance": [],
        }],
        "deferred_contracts": [],
    }
    snapshot = registry_codec.Snapshot({}, registry, {common.REGISTRY: b"{}"})
    target = MagicMock()
    target.exists.return_value = False
    packet = {"checked_probes": {"probe": count}}
    outputs = {common.REGISTRY: b"{}", evidence.PRIMARY: json.dumps(packet).encode()}
    with patch.object(registry_codec, "load", return_value=snapshot):
        with patch.object(common, "safe", return_value=target):
            with pytest.raises(ValueError, match="invalid checked-probe JSON types"):
                evidence.validate_outputs(Path("."), snapshot, outputs)


@pytest.mark.parametrize("packet", [None, [], "not-a-packet"])
def test_nonobject_packet_is_reported_without_aborting_registry_validation(packet: object) -> None:
    errors: list[str] = []
    evidence.validate(Path("."), {}, {evidence.PRIMARY: ("unused", packet)}, errors)
    assert errors == ["HTTP-52 execution closure: HTTP-52 packet must be a JSON object"]
