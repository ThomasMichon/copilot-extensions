"""Truthful search-mode execution controls without native service setup."""

from __future__ import annotations

import numpy as np
import pytest

from agent_index.engine.client import EngineUnavailableError
from agent_index.search.engine import SearchEngine
from agent_index.store.store import SearchResult


class _DetailedTestStore:
    def __init__(self, *, fts_available: bool = True) -> None:
        self.fts_available = fts_available
        self.fts_calls = 0
        self.search_all_calls = 0
        self.search_calls: list[str] = []

    def _result(self, chunk_id: str = "fixture") -> SearchResult:
        return SearchResult(
            chunk_id=chunk_id,
            score=1.0,
            source="fixture:source",
            file_path=f"{chunk_id}.md",
            chunk_type="text",
            language="markdown",
            content="fixture",
            content_hash=f"hash:{chunk_id}",
            line_start=1,
            line_end=1,
            metadata={},
        )

    def fts_search(self, *args: object, **kwargs: object) -> list[SearchResult]:
        self.fts_calls += 1
        return [self._result("fts")]

    def search_all(
        self,
        vectors: dict[str, object],
        query: str,
        **kwargs: object,
    ) -> list[SearchResult]:
        self.search_all_calls += 1
        return [self._result("hybrid")]

    def search(
        self,
        model_id: str,
        vector: object,
        **kwargs: object,
    ) -> list[SearchResult]:
        self.search_calls.append(model_id)
        return [self._result(model_id)]


class _QueryClient:
    def __init__(self, *, unavailable: bool = False) -> None:
        self.unavailable = unavailable
        self.calls = 0

    def embed_query(self, query: str) -> np.ndarray:
        self.calls += 1
        if self.unavailable:
            raise EngineUnavailableError("fixture unavailable")
        return np.array([1.0, 0.0], dtype=np.float32)


def test_strict_fts_reports_mode_without_query_embedding() -> None:
    store = _DetailedTestStore(fts_available=True)
    engine = SearchEngine({"prose": _QueryClient()}, store)  # type: ignore[arg-type]

    execution = engine.search_detailed("needle", mode="fts")

    assert [hit.chunk_id for hit in execution.hits] == ["fts"]
    assert execution.mode == "fts"
    assert execution.score_type == "bm25"
    assert execution.degraded is False
    assert store.fts_calls == 1
    assert engine._engine_clients["prose"].calls == 0


def test_strict_vector_never_calls_fts() -> None:
    store = _DetailedTestStore(fts_available=True)
    engine = SearchEngine({"prose": _QueryClient()}, store)  # type: ignore[arg-type]

    execution = engine.search_detailed("needle", mode="vector")

    assert [hit.chunk_id for hit in execution.hits] == ["prose"]
    assert execution.mode == "vector"
    assert execution.score_type == "cosine"
    assert execution.degraded is False
    assert store.fts_calls == 0
    assert store.search_calls == ["prose"]


def test_hybrid_all_engine_down_returns_truthful_fts_fallback() -> None:
    store = _DetailedTestStore(fts_available=True)
    engine = SearchEngine({"prose": _QueryClient(unavailable=True)}, store)  # type: ignore[arg-type]

    execution = engine.search_detailed("needle", mode="hybrid")

    assert [hit.chunk_id for hit in execution.hits] == ["fts"]
    assert execution.mode == "fts_fallback"
    assert execution.score_type == "bm25"
    assert execution.degraded is True
    assert execution.degradation_reason == "all_engines_unavailable_fts_fallback"
    assert execution.used_engines == []
    assert execution.unavailable_engines == ["prose"]


def test_hybrid_no_configured_engine_returns_fts_fallback() -> None:
    store = _DetailedTestStore(fts_available=True)
    engine = SearchEngine({}, store)  # type: ignore[arg-type]

    execution = engine.search_detailed("needle", mode="hybrid")

    assert [hit.chunk_id for hit in execution.hits] == ["fts"]
    assert execution.mode == "fts_fallback"
    assert execution.degradation_reason == "all_engines_unavailable_fts_fallback"
    assert execution.unavailable_engines == []


def test_hybrid_partial_engine_failure_reports_degradation() -> None:
    store = _DetailedTestStore(fts_available=True)
    engine = SearchEngine(
        {
            "code": _QueryClient(unavailable=True),
            "prose": _QueryClient(),
        },
        store,  # type: ignore[arg-type]
    )

    execution = engine.search_detailed("needle", mode="hybrid")

    assert [hit.chunk_id for hit in execution.hits] == ["hybrid"]
    assert execution.mode == "hybrid"
    assert execution.score_type == "rrf_normalized"
    assert execution.degraded is True
    assert execution.degradation_reason == "partial_engine_failure"
    assert execution.used_engines == ["prose"]
    assert execution.unavailable_engines == ["code"]


def test_hybrid_without_fts_reports_multi_vector() -> None:
    store = _DetailedTestStore(fts_available=False)
    engine = SearchEngine(
        {"prose": _QueryClient()},
        store,  # type: ignore[arg-type]
    )

    execution = engine.search_detailed("needle", mode="hybrid")

    assert [hit.chunk_id for hit in execution.hits] == ["prose"]
    assert execution.mode == "multi_vector"
    assert execution.score_type == "cosine"
    assert execution.degraded is True
    assert execution.degradation_reason == "fts_unavailable"
    assert execution.used_engines == ["prose"]


def test_invalid_mode_refuses_before_embedding() -> None:
    store = _DetailedTestStore(fts_available=True)
    client = _QueryClient()
    engine = SearchEngine({"prose": client}, store)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="invalid search mode"):
        engine.search_detailed("needle", mode="unexpected")

    assert client.calls == 0
    assert store.fts_calls == 0
    assert store.search_calls == []


def test_strict_fts_unavailable_refuses_before_embedding() -> None:
    store = _DetailedTestStore(fts_available=False)
    client = _QueryClient()
    engine = SearchEngine({"prose": client}, store)  # type: ignore[arg-type]

    with pytest.raises(RuntimeError, match="FTS index is not available"):
        engine.search_detailed("needle", mode="fts")

    assert client.calls == 0
    assert store.fts_calls == 0


def test_strict_vector_unavailable_engine_refuses_fallback() -> None:
    store = _DetailedTestStore(fts_available=True)
    engine = SearchEngine(
        {"prose": _QueryClient(unavailable=True)},
        store,  # type: ignore[arg-type]
    )

    with pytest.raises(EngineUnavailableError, match="strict vector search"):
        engine.search_detailed("needle", mode="vector")

    assert store.fts_calls == 0
    assert store.search_calls == []
