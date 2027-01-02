"""Durable state boundary bound to exact selected routes, not process reports."""

from __future__ import annotations

from typing import Any

KEY = "selected_storage"
RETIREMENT_ONLY = "retirement_only"
ROLLBACK_ONLY = "rollback_only"
STORAGE_SLOTS = ("active", "previous", RETIREMENT_ONLY, ROLLBACK_ONLY)


def _validated(value: object) -> bool:
    return type(value) is str and len(value) == 64 and not set(value) - set("0123456789abcdef")


def storage_boundary(table: dict[str, Any], endpoint: dict[str, Any]) -> str | None:
    records = table.get(KEY)
    if not isinstance(records, dict):
        return None
    for slot in STORAGE_SLOTS:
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
    for slot in STORAGE_SLOTS:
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


def verified_republication(table: dict[str, Any], endpoint: dict[str, Any]) -> str | None:
    """Rebind only after an explicit native process identity was revalidated."""
    for slot in ("active", "previous", ROLLBACK_ONLY):
        previous = table.get(slot)
        if isinstance(previous, dict) and {**previous, "generation": endpoint.get("generation")} == endpoint:
            return storage_boundary(table, previous)
    return None


def retired_route(table: dict[str, Any], active: dict[str, Any]) -> dict[str, Any]:
    if not storage_boundary(table, active):
        return {}
    retired = {RETIREMENT_ONLY: active}
    previous = table.get("previous")
    if isinstance(previous, dict) and storage_boundary(table, previous):
        retired[ROLLBACK_ONLY] = previous
    return retired


def predecessor_evidence(table: dict[str, Any]) -> Any:
    """Return a predecessor for storage verification, never client routing."""
    previous = table.get("previous")
    return table.get(RETIREMENT_ONLY) if previous is None else previous


def selection(current: dict[str, Any], table: dict[str, Any], boundary: str | None, republish: bool) -> str | None:
    return verified_republication(current, table["active"]) if republish else boundary
