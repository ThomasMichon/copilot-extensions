"""Strict proof that an Azure DevOps PR response names the addressed repository.

``az repos pr show`` reads a PR by organization and number alone, so a slug
recovered from a tracked PR URL is proven only by the response itself. Both
the plain and native snapshots hold that response to reconciliation's strict
field parsing, from the one read they already make.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .base import ProviderError
from .pr_source import source_object, source_text


def require_target(data: dict[str, Any], project: str, name: str) -> None:
    """Prove *data* names *project*/*name* (by name or ID); a non-string
    identity field is malformed, never coerced to text."""
    repository = source_object(data, "repository")
    if name.casefold() not in {source_text(repository, key).casefold() for key in ("name", "id")} - {""}:
        raise ProviderError("ADO PR metadata does not match the addressed repository")
    native_project = source_object(repository, "project")
    if project.casefold() not in {source_text(native_project, key).casefold() for key in ("name", "id")} - {""}:
        raise ProviderError("ADO PR metadata does not match the addressed project")


def strict_reader_factory(project: str, name: str) -> Callable[..., Any]:
    """A native-observation reader factory whose PR read is target-proven."""

    def factory(*args: Any, **kwargs: Any) -> Any:
        from .azure_observation_reads import AdoReader

        reader = AdoReader(*args, **kwargs)
        read = reader.pr

        def pr() -> Any:
            data = read()
            require_target(data if isinstance(data, dict) else {}, project, name)
            return data

        setattr(reader, "pr", pr)
        return reader

    return factory
