"""Hosted search reads sharing the existing query and drain owners."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Annotated, Any, Literal

from fastapi import FastAPI, Query, Request
from pydantic import BaseModel, ConfigDict, Discriminator, Field, Tag

from .hosted_query_contract import DETAILED_VERSION, VERSION
from .query_surface import execution_to_dict, format_error, hit_to_dict

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

log = logging.getLogger("agent-index.server")


class _QueryRead(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    limit: int = 10
    source: str | None = None
    language: str | None = None
    repo: str | None = None
    file_path_glob: str | None = None
    labels: list[str] | None = None
    camera: list[str] | None = None
    voice: list[str] | None = None
    include_metadata: bool = False


class SearchRead(_QueryRead):
    """Version 1 selectors for the existing search operation."""

    query_contract_version: Annotated[int, Field(strict=True, ge=VERSION, le=VERSION)]
    query: str
    model: str | None = None


class SearchReadV2(_QueryRead):
    """Version 2 search selectors with explicit mode and execution metadata."""

    query_contract_version: Annotated[
        int, Field(strict=True, ge=DETAILED_VERSION, le=DETAILED_VERSION)
    ]
    query: str
    model: str | None = None
    mode: Literal["hybrid", "vector", "fts"] = "hybrid"


class SimilarRead(_QueryRead):
    """Version 1 selectors for the indexed chunk's own embedding space."""

    query_contract_version: Annotated[int, Field(strict=True, ge=VERSION, le=VERSION)]
    chunk_id: str
    min_score: float = 0.0


def _search_version_tag(value: Any) -> str | None:
    if isinstance(value, dict):
        version = value.get("query_contract_version")
        if type(version) is int and version in (VERSION, DETAILED_VERSION):
            return str(version)
    elif isinstance(value, SearchRead):
        return str(VERSION)
    elif isinstance(value, SearchReadV2):
        return str(DETAILED_VERSION)
    return None


SearchPayload = Annotated[
    Annotated[SearchRead, Tag("1")] | Annotated[SearchReadV2, Tag("2")],
    Discriminator(_search_version_tag),
]


def _run_query(
    get_engine: Callable[[], Any],
    invalidate_engine: Callable[[], None],
    term: str,
    filters: dict[str, Any],
    *,
    similar: bool = False,
    include_metadata: bool = False,
) -> dict[str, Any]:
    key = "id" if similar else "query"
    try:
        engine = get_engine()
        operation = engine.find_similar if similar else engine.search
        hits = operation(term, **filters)
        return {
            key: term,
            "available": True,
            "hits": [hit_to_dict(hit, include_metadata=include_metadata) for hit in hits],
        }
    except Exception as exc:
        invalidate_engine()
        log.debug(
            "Find-similar unavailable" if similar else "Search unavailable",
            exc_info=True,
        )
        return {key: term, "available": False, "error": format_error(exc), "hits": []}


def _run_detailed_query(
    get_engine: Callable[[], Any],
    invalidate_engine: Callable[[], None],
    term: str,
    filters: dict[str, Any],
    *,
    include_metadata: bool = False,
) -> dict[str, Any]:
    try:
        engine = get_engine()
        execution = engine.search_detailed(term, **filters)
        return {
            "query_contract_version": DETAILED_VERSION,
            "query": term,
            "available": True,
            "hits": [
                hit_to_dict(hit, include_metadata=include_metadata) for hit in execution.hits
            ],
            "execution": execution_to_dict(execution),
        }
    except ValueError as exc:
        log.debug("Detailed search rejected request", exc_info=True)
        return {
            "query_contract_version": DETAILED_VERSION,
            "query": term,
            "available": False,
            "error": format_error(exc),
            "hits": [],
        }
    except Exception as exc:
        invalidate_engine()
        log.debug("Detailed search unavailable", exc_info=True)
        return {
            "query_contract_version": DETAILED_VERSION,
            "query": term,
            "available": False,
            "error": format_error(exc),
            "hits": [],
        }


def register_query_routes(
    app: FastAPI,
    *,
    get_engine: Callable[[], Any],
    invalidate_engine: Callable[[], None],
    track_read: Callable[[Request], AbstractContextManager[None]],
) -> None:
    """Bind legacy and versioned reads to the same selected engine and read gate."""

    @app.get("/search")
    def search(
        request: Request,
        q: str,
        source: str | None = None,
        language: str | None = None,
        repo: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        with track_read(request):
            return _run_query(
                get_engine,
                invalidate_engine,
                q,
                {
                    "limit": limit,
                    "source": source,
                    "language": language,
                    "repo": repo,
                },
            )

    @app.get("/similar")
    def similar(
        request: Request,
        chunk_id: Annotated[str, Query(alias="id")],
        limit: int = 10,
        source: str | None = None,
    ) -> dict[str, Any]:
        with track_read(request):
            return _run_query(
                get_engine,
                invalidate_engine,
                chunk_id,
                {
                    "limit": limit,
                    "source": source,
                },
                similar=True,
            )

    @app.post("/search")
    def search_read(request: Request, body: SearchPayload) -> dict[str, Any]:
        with track_read(request):
            filters = body.model_dump(
                exclude={"query", "query_contract_version", "include_metadata"}
            )
            if isinstance(body, SearchReadV2):
                return _run_detailed_query(
                    get_engine,
                    invalidate_engine,
                    body.query,
                    filters,
                    include_metadata=body.include_metadata,
                )
            result = _run_query(
                get_engine,
                invalidate_engine,
                body.query,
                filters,
                include_metadata=body.include_metadata,
            )
            return {"query_contract_version": VERSION, **result}

    @app.post("/similar")
    def similar_read(request: Request, body: SimilarRead) -> dict[str, Any]:
        with track_read(request):
            result = _run_query(
                get_engine,
                invalidate_engine,
                body.chunk_id,
                body.model_dump(
                    exclude={
                        "chunk_id",
                        "query_contract_version",
                        "include_metadata",
                    }
                ),
                similar=True,
                include_metadata=body.include_metadata,
            )
            return {"query_contract_version": VERSION, **result}
