"""Join explicitly identified measured calls without summing competing sources."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agent_logger.sessions import SessionRef
from agent_logger.usage_features import _identifier, _tokens
from agent_logger.usage_ledger import (
    MAX_SESSION_RECORDS,
    UsageEvidenceError,
    load_session_evidence_from_reader,
    validate_values,
)


def enrich_features(
    features: dict[str, Any], ref: SessionRef, *, usage_store: Path | None = None,
    additional_records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    from agent_logger.usage_reader import read_session_evidence_members, read_session_member
    from agent_logger.usage_sqlite import (
        UsageRowLimitError,
        iter_sqlite_session_usage_pages,
        read_sqlite_usage,
    )

    records: list[dict[str, Any]] = list(additional_records or [])
    if ref.kind == "archive":
        evidence_members = read_session_evidence_members(ref)

        def _read_member(name: str, limit: int) -> bytes | None:
            data = evidence_members.get(name)
            if data is not None and len(data) > limit:
                raise UsageEvidenceError("accounting artifact byte limit exceeded")
            return data
    else:
        def _read_member(name: str, limit: int) -> bytes | None:
            return read_session_member(ref, name, max_bytes=limit)

    saved_records, _, _ = load_session_evidence_from_reader(
        None,
        _read_member,
        accepted_session_ids=frozenset({ref.id.lower(), features["session_id"].lower()}),
        case_insensitive_session_id=True,
        require_coverage=False,
    )
    records.extend(saved_records)
    if usage_store is not None:
        ids = {ref.id, features["session_id"]}
        try:
            rows = read_sqlite_usage(usage_store, ids)
            records.extend(row for batch in rows.values() for row in batch)
        except UsageRowLimitError:
            for sid in sorted(ids):
                for page in iter_sqlite_session_usage_pages(usage_store, sid):
                    records.extend(page)
    return pair_measured_features(features, records)


def pair_measured_features(
    features: dict[str, Any], records: list[dict[str, Any]],
) -> dict[str, Any]:
    """Only a unique API ID match is defensible for external scalar evidence."""
    if len(records) > MAX_SESSION_RECORDS:
        raise UsageEvidenceError("calibration evidence record limit exceeded")
    index: dict[str, list[dict[str, Any]]] = {}
    for call in features["calls"]:
        if call["api_call_id"]:
            index.setdefault(call["api_call_id"], []).append(call)
    paired: dict[str, set[str]] = {}
    unmatched = ambiguous = 0
    for record in records:
        if not isinstance(record, dict) or record.get("source") not in ("session-store", "transcript"):
            raise UsageEvidenceError("invalid measured feature source")
        values = validate_values(record.get("values"))
        if values.get("parent_tool_call_id") or values.get("agent_id"):
            # Child-owned records are excluded before root-identity checks so a
            # child's distinct source_session_id cannot fail extraction.
            continue
        for identity in (record.get("session_id"), values.get("source_session_id")):
            normalized = _identifier(identity)
            if identity is not None and (not normalized or normalized.lower() != features["session_id"]):
                raise UsageEvidenceError("measured feature session identity mismatch")
        api = _identifier(values.get("api_call_id"))
        candidates = index.get(api, []) if api else []
        if len(candidates) != 1:
            unmatched += not candidates
            ambiguous += bool(candidates)
            continue
        if record.get("multiplicity", 1) != 1:
            ambiguous += 1
            continue
        call = candidates[0]
        observed_model = _identifier(values.get("model"))
        if observed_model and call["model"] and observed_model != call["model"]:
            raise UsageEvidenceError("conflicting measured feature model")
        call["model"] = observed_model or call["model"]
        for source, target in (("input_tokens", "input_tokens"), ("output_tokens", "output_tokens")):
            value = _tokens(values.get(source))
            if value is not None:
                if call[target] is not None and call[target] != value:
                    raise UsageEvidenceError("conflicting measured feature tokens")
                call[target] = value
        if api is not None:
            paired.setdefault(record["source"], set()).add(api)
    features["evidence_join"] = {
        "paired_calls_by_source": {source: len(ids) for source, ids in sorted(paired.items())},
        "unmatched_records": unmatched, "ambiguous_records": ambiguous,
        "policy": "unique API ID only; competing sources are not additive",
    }
    if all(call["model"] for call in features["calls"]):
        features["warnings"] = [value for value in features["warnings"] if value != "unknown-model"]
    return features
