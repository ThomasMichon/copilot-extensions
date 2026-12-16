"""Live capture and retained packet validation keep separate probe identities."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import bridge_http52_evidence as evidence
import bridge_http_retained_evidence as common


def test_original_packet_keeps_its_exact_probe_map() -> None:
    root = Path(__file__).resolve().parents[1]
    packet = json.loads((root / evidence.PRIMARY).read_bytes())
    with patch.object(common, "validate") as validate:
        evidence.validate(root, {}, {evidence.PRIMARY: ("unused", packet)}, [])
    spec = validate.call_args.args[0]
    assert spec.probes == packet["checked_probes"]
    assert spec is not evidence.SPEC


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
