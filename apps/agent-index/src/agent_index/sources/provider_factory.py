"""Positive identity for manifest-backed factories in the connector registry."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agent_index.sources.providers import CliSourceConnector, ProviderManifest


@dataclass(frozen=True)
class ExternalProviderFactory:
    manifest: ProviderManifest

    def __call__(self, *, source: str, **_kwargs: Any) -> CliSourceConnector:
        from agent_index.sources.providers import CliSourceConnector

        return CliSourceConnector(source, self.manifest)
