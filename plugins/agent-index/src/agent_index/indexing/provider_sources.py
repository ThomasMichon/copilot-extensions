"""External-only source admission and actual-callable compatibility."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agent_index.indexing.engine import SourceSpec

CONTRACT_ID = "external-provider-source-v1"


def configured_repo_path(entry: Mapping[str, Any]) -> Any:
    """Keep contributing-checkout metadata out of explicit provider requirements."""
    if entry.get("type") == "provider":
        if any(
            field in entry
            for field in (
                "repo",
                "path",
                "repo_path",
                "ref",
                "auth",
                "trust_domain",
                "remote",
            )
        ):
            raise ValueError(
                f"External provider source {entry.get('name')!r} cannot select "
                "built-in path/auth fields"
            )
        return None
    return entry.get("_repo_path")


def execution_versions(selected: object) -> list[int]:
    """Report only explicit v1 support on the selected execution callable."""
    if not callable(selected):
        return []
    versions = getattr(selected, "external_provider_source_versions", ())
    if not isinstance(versions, (tuple, list, set, frozenset)):
        return []
    return [1] if any(type(version) is int and version == 1 for version in versions) else []


def require_execution(indexer: object, worker: object) -> None:
    """Require the actual selected default worker and indexing callable."""
    if not execution_versions(indexer) or not execution_versions(worker):
        raise RuntimeError(
            f"Selected core/default worker does not support {CONTRACT_ID}; "
            "select a compatible installed runtime before using provider sources"
        )


def connector_kwargs(spec: SourceSpec) -> dict[str, object]:
    """Keep external-only selection separate from built-in credentials/paths."""
    if any(
        getattr(spec, field) is not None
        for field in (
            "repo",
            "repo_path",
            "ref",
            "auth_account",
            "auth_gateway",
            "auth_relay",
            "trust_domain",
            "remote_url",
        )
    ):
        raise ValueError(
            f"External provider source {spec.name!r} cannot select built-in path/auth fields"
        )
    return {"require_provider": True}


def require_provider_sources(specs: Iterable[SourceSpec]) -> None:
    """Preflight explicit providers before stores or other sources are opened."""
    for spec in specs:
        if spec.type == "provider":
            from agent_index.sources import require_provider_source

            connector_kwargs(spec)
            require_provider_source(spec.name)
