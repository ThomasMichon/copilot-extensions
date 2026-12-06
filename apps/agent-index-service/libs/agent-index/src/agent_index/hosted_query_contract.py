"""Compatibility contract for optional hosted query selectors."""

from __future__ import annotations

from typing import Any

SCHEMA = "agent-index.hosted-query"
VERSION = 1


def hosted_query_contract() -> dict[str, Any]:
    """Describe the query contract implemented by this running receiver."""
    return {"schema": SCHEMA, "versions": [VERSION]}


def require_hosted_query_v1(health: dict[str, Any]) -> None:
    """Refuse richer queries when the selected peer has no compatible contract."""
    contract = health.get("query_contract")
    if not isinstance(contract, dict) or contract.get("schema") != SCHEMA:
        raise RuntimeError("Selected receiver does not support hosted query v1")
    versions = contract.get("versions")
    if (
        not isinstance(versions, list)
        or not versions
        or any(type(version) is not int or version < 1 for version in versions)
        or VERSION not in versions
    ):
        raise RuntimeError("Selected receiver does not support hosted query v1")


def validate_hosted_query_response(
    result: dict[str, Any],
    *,
    include_metadata: bool,
) -> None:
    """Reject missing contract semantics instead of accepting broader results."""
    version = result.get("query_contract_version")
    hits = result.get("hits")
    if (
        type(version) is not int
        or version != VERSION
        or type(result.get("available")) is not bool
        or not isinstance(hits, list)
        or any(not isinstance(hit, dict) for hit in hits)
        or (include_metadata and any(not isinstance(hit.get("metadata"), dict) for hit in hits))
        or (
            result.get("available") is False
            and (hits or not isinstance(result.get("error"), str) or not result["error"])
        )
    ):
        raise RuntimeError("Receiver returned an invalid hosted query v1 response")
