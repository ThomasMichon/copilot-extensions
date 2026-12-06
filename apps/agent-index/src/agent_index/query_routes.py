"""Hosted search reads sharing the existing query and drain owners."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import FastAPI, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from .hosted_query_contract import VERSION
from .query_surface import format_error, hit_to_dict

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

log = logging.getLogger("agent-index.server")


class _QueryRead(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    query_contract_version: Annotated[int, Field(strict=True, ge=VERSION, le=VERSION)]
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
    """Versioned selectors for the existing search operation."""

    query: str
    model: str | None = None


class SimilarRead(_QueryRead):
    """Versioned selectors for the indexed chunk's own embedding space."""

    chunk_id: str
    min_score: float = 0.0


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
    def search_read(request: Request, body: SearchRead) -> dict[str, Any]:
        with track_read(request):
            result = _run_query(
                get_engine,
                invalidate_engine,
                body.query,
                body.model_dump(exclude={"query", "query_contract_version", "include_metadata"}),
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
