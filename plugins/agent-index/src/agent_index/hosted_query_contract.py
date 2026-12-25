"""Compatibility contract for optional hosted query selectors and search modes."""

from __future__ import annotations

from typing import Any

SCHEMA = "agent-index.hosted-query"
VERSION = 1
DETAILED_VERSION = 2
SUPPORTED_VERSIONS = (VERSION, DETAILED_VERSION)
VALID_SEARCH_MODES = ("hybrid", "vector", "fts")
VALID_EXECUTION_MODES = ("hybrid", "vector", "multi_vector", "fts", "fts_fallback")
VALID_SCORE_TYPES = ("rrf_normalized", "vector_normalized", "cosine", "bm25")
_EXECUTION_KEYS = frozenset({
    "mode",
    "score_type",
    "degraded",
    "degradation_reason",
    "used_engines",
    "unavailable_engines",
})


def hosted_query_contract() -> dict[str, Any]:
    """Describe the query contract implemented by this running receiver."""
    return {"schema": SCHEMA, "versions": list(SUPPORTED_VERSIONS)}


def require_hosted_query_version(health: dict[str, Any], version: int) -> None:
    """Refuse versioned queries when the selected peer has no compatible contract."""
    contract = health.get("query_contract")
    if not isinstance(contract, dict) or contract.get("schema") != SCHEMA:
        raise RuntimeError(f"Selected receiver does not support hosted query v{version}")
    versions = contract.get("versions")
    if (
        not isinstance(versions, list)
        or not versions
        or any(type(item) is not int or item < 1 for item in versions)
        or version not in versions
    ):
        raise RuntimeError(f"Selected receiver does not support hosted query v{version}")


def require_hosted_query_v1(health: dict[str, Any]) -> None:
    """Refuse richer queries when the selected peer has no compatible v1 contract."""
    require_hosted_query_version(health, VERSION)


def _valid_engine_names(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(name, str) and bool(name) for name in value)


def _valid_execution(execution: Any) -> bool:
    if not isinstance(execution, dict) or set(execution) != _EXECUTION_KEYS:
        return False
    mode = execution["mode"]
    score_type = execution["score_type"]
    degraded = execution["degraded"]
    reason = execution["degradation_reason"]
    if (
        mode not in VALID_EXECUTION_MODES
        or score_type not in VALID_SCORE_TYPES
        or type(degraded) is not bool
        or not _valid_engine_names(execution["used_engines"])
        or not _valid_engine_names(execution["unavailable_engines"])
    ):
        return False
    if degraded:
        return isinstance(reason, str) and bool(reason)
    return reason is None


def validate_hosted_query_response(
    result: dict[str, Any],
    *,
    include_metadata: bool,
    expected_version: int = VERSION,
) -> None:
    """Reject missing contract semantics instead of accepting broader results."""
    version = result.get("query_contract_version")
    hits = result.get("hits")
    available = result.get("available")
    invalid = (
        type(version) is not int
        or version != expected_version
        or type(available) is not bool
        or not isinstance(hits, list)
        or any(not isinstance(hit, dict) for hit in hits)
        or (include_metadata and any(not isinstance(hit.get("metadata"), dict) for hit in hits))
        or (
            available is False
            and (hits or not isinstance(result.get("error"), str) or not result["error"])
        )
    )
    if expected_version == DETAILED_VERSION:
        if available is True:
            invalid = invalid or not _valid_execution(result.get("execution"))
        elif available is False:
            invalid = invalid or ("execution" in result)
    if invalid:
        raise RuntimeError(
            f"Receiver returned an invalid hosted query v{expected_version} response"
        )
