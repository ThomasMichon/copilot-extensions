"""Durable state boundary bound to exact selected routes, not process reports."""

from __future__ import annotations

from typing import Any

KEY = "selected_storage"


def _validated(value: object) -> bool:
    return type(value) is str and len(value) == 64 and not set(value) - set("0123456789abcdef")


def storage_boundary(table: dict[str, Any], endpoint: dict[str, Any]) -> str | None:
    records = table.get(KEY)
    if not isinstance(records, dict):
        return None
    for slot in ("active", "previous"):
        proof = records.get(slot)
        if table.get(slot) != endpoint or not isinstance(proof, dict) or proof.get("endpoint") != endpoint:
            continue
        boundary = proof.get("boundary")
        if isinstance(boundary, str) and _validated(boundary):
            return boundary
    return None


def carry_storage(previous: dict[str, Any], following: dict[str, Any]) -> dict[str, Any]:
    """Keep state proofs only for the exact route rows a mutation retains."""
    proofs = {}
    for slot in ("active", "previous"):
        endpoint = following.get(slot)
        if isinstance(endpoint, dict):
            proof = storage_boundary(following, endpoint) or storage_boundary(previous, endpoint)
            if proof is not None:
                proofs[slot] = {"endpoint": endpoint, "boundary": proof}
    result = {key: value for key, value in following.items() if key != KEY}
    if proofs:
        result[KEY] = proofs
    return result


def attest_active_storage(table: dict[str, Any], boundary: str | None) -> None:
    if boundary is not None:
        if not _validated(boundary):
            raise ValueError("invalid selected storage boundary")
        table[KEY] = {"active": {"endpoint": table["active"], "boundary": boundary}}
