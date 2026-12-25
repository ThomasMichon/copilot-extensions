"""Generic source connector registry for agent-index."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from agent_index.sources.azure_devops import AzureDevOpsConnector
from agent_index.sources.base import FileEntry, SourceConnector
from agent_index.sources.git_repo import GitRepoConnector
from agent_index.sources.github import GitHubConnector

ConnectorFactory = Callable[..., SourceConnector]
_CONNECTORS: dict[str, ConnectorFactory] = {}

__all__ = [
    "ConnectorFactory",
    "FileEntry",
    "SourceConnector",
    "get_connector",
    "register_connector",
    "registered_source_prefixes",
    "require_provider_source",
]


def register_connector(name: str, factory: ConnectorFactory) -> None:
    """Register a connector factory under a source name prefix."""
    if not name:
        raise ValueError("Connector name must be non-empty")
    _CONNECTORS[name] = factory


def registered_source_prefixes() -> frozenset[str]:
    """Source-name prefixes owned by a registered connector.

    A stored chunk source is "live" iff a currently-registered connector owns
    its scheme -- the bare crawl-marker name (``git``) or any hierarchical
    source it emits (``git:<repo>``, ``git:<repo>:commits``,
    ``github:<owner>/<repo>:issues``, ...). Source GC derives its live set from
    this so it stays correct as connectors are added, instead of hardcoding
    each scheme (the #116 extraction gap, where GC knew only VEI's ``forge:*``
    and purged the generic ``git:*`` index on every full reindex).
    """
    return frozenset(_CONNECTORS)


def _connector_factory(source: str) -> ConnectorFactory:
    if source in _CONNECTORS:
        return _CONNECTORS[source]

    for prefix in sorted(_CONNECTORS, key=len, reverse=True):
        if source.startswith(f"{prefix}:"):
            return _CONNECTORS[prefix]

    raise ValueError(f"Unknown source: {source!r}. No connector is registered.")


def _provider_factory(source: str) -> ConnectorFactory:
    from agent_index.sources.provider_factory import ExternalProviderFactory

    try:
        factory = _connector_factory(source)
    except ValueError as exc:
        raise ValueError(
            f"External provider required for {source!r}; no admitted manifest-backed "
            "factory is registered. Check providers.d findings."
        ) from exc
    if not isinstance(factory, ExternalProviderFactory):
        raise ValueError(
            f"External provider required for {source!r}; selected factory is not "
            "manifest-backed. Check providers.d findings."
        )
    return factory


def require_provider_source(source: str) -> None:
    """Refuse a non-provider selection without constructing any connector."""
    _provider_factory(source)


def get_connector(
    source: str, *, require_provider: object = False, **kwargs: Any,
) -> SourceConnector:
    """Resolve exact/longest prefix, optionally requiring an external factory."""
    if type(require_provider) is not bool:
        raise ValueError("require_provider must be a bool")
    factory = _provider_factory(source) if require_provider else _connector_factory(source)
    return factory(source=source, **kwargs)


register_connector("git", GitRepoConnector)
register_connector("github", GitHubConnector)
register_connector("ado", AzureDevOpsConnector)
register_connector("azure-devops", AzureDevOpsConnector)
