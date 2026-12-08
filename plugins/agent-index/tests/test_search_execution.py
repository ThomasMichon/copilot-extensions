"""Truthful search-mode execution controls without native service setup."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from typing import Any, cast

import numpy as np
import pytest

from agent_index.engine.client import EngineUnavailableError
from agent_index.search.engine import SearchEngine
from agent_index.store.store import SearchResult
from agent_index.store.source_layout import SourceLayoutError


class _DetailedTestStore:
    def __init__(
        self,
        *,
        fts_available: bool = True,
        fts_error: Exception | None = None,
        fts_hits: list[SearchResult] | None = None,
    ) -> None:
        self.fts_available = fts_available
        self.fts_error = fts_error
        self.fts_hits = fts_hits
        self.fts_calls = 0
        self.fts_limits: list[int] = []
        self.search_all_calls = 0
        self.search_all_limits: list[int] = []
        self.search_all_fts_hits: list[tuple[str, float]] | None = None
        self.search_calls: list[str] = []
        self.search_limits: dict[str, int] = {}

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
        limit = kwargs.get("limit")
        if isinstance(limit, int):
            self.fts_limits.append(limit)
        if self.fts_error is not None:
            raise self.fts_error
        if self.fts_hits is not None:
            return self.fts_hits
        return [self._result("fts")]

    def search_all(
        self,
        vectors: dict[str, object],
        query: str,
        **kwargs: object,
    ) -> list[SearchResult]:
        self.search_all_calls += 1
        limit = kwargs.get("limit")
        if isinstance(limit, int):
            self.search_all_limits.append(limit)
        fts_hits = kwargs.get("fts_hits")
        if isinstance(fts_hits, list):
            self.search_all_fts_hits = cast(
                list[tuple[str, float]],
                fts_hits,
            )
        return [self._result("hybrid")]

    def search(
        self,
        model_id: str,
        vector: object,
        **kwargs: object,
    ) -> list[SearchResult]:
        self.search_calls.append(model_id)
        limit = kwargs.get("limit")
        if isinstance(limit, int):
            self.search_limits[model_id] = limit
        return [self._result(model_id)]


class _QueryClient:
    def __init__(self, *, unavailable: bool = False) -> None:
        self.unavailable = unavailable
        self.calls = 0

    def embed_query(self, query: str) -> np.ndarray[Any, Any]:
        self.calls += 1
        if self.unavailable:
            raise EngineUnavailableError("fixture unavailable")
        return np.array([1.0, 0.0], dtype=np.float32)


def _engine(
    clients: dict[str, Any],
    store: Any,
) -> SearchEngine:
    return SearchEngine(cast(Any, clients), cast(Any, store))


def test_strict_fts_reports_mode_without_query_embedding() -> None:
    store = _DetailedTestStore(fts_available=True)
    client = _QueryClient()
    engine = _engine({"prose": client}, store)

    execution = engine.search_detailed("needle", mode="fts")

    assert [hit.chunk_id for hit in execution.hits] == ["fts"]
    assert execution.mode == "fts"
    assert execution.score_type == "bm25"
    assert execution.degraded is False
    assert store.fts_calls == 1
    assert client.calls == 0


def test_strict_vector_never_calls_fts() -> None:
    store = _DetailedTestStore(fts_available=True)
    engine = _engine({"prose": _QueryClient()}, store)

    execution = engine.search_detailed("needle", mode="vector")

    assert [hit.chunk_id for hit in execution.hits] == ["prose"]
    assert execution.mode == "vector"
    assert execution.score_type == "cosine"
    assert execution.degraded is False
    assert store.fts_calls == 0
    assert store.search_calls == ["prose"]


def test_hybrid_all_engine_down_returns_truthful_fts_fallback() -> None:
    store = _DetailedTestStore(fts_available=True)
    engine = _engine({"prose": _QueryClient(unavailable=True)}, store)

    execution = engine.search_detailed("needle", mode="hybrid")

    assert [hit.chunk_id for hit in execution.hits] == ["fts"]
    assert execution.mode == "fts_fallback"
    assert execution.score_type == "bm25"
    assert execution.degraded is True
    assert execution.degradation_reason == "all_engines_unavailable_fts_fallback"
    assert execution.used_engines == []
    assert execution.unavailable_engines == ["prose"]


def test_hybrid_fts_fallback_propagates_fts_error() -> None:
    store = _DetailedTestStore(
        fts_available=True,
        fts_error=RuntimeError("FTS failure"),
    )
    engine = _engine({"prose": _QueryClient(unavailable=True)}, store)

    with pytest.raises(RuntimeError, match="FTS failure"):
        engine.search_detailed("needle", mode="hybrid")


def test_hybrid_no_configured_engine_returns_fts_fallback() -> None:
    store = _DetailedTestStore(fts_available=True)
    engine = _engine({}, store)

    execution = engine.search_detailed("needle", mode="hybrid")

    assert [hit.chunk_id for hit in execution.hits] == ["fts"]
    assert execution.mode == "fts_fallback"
    assert execution.degradation_reason == "all_engines_unavailable_fts_fallback"
    assert execution.unavailable_engines == []


def test_single_engine_hybrid_without_lexical_hits_reports_normalized_vector() -> None:
    store = _DetailedTestStore(fts_available=True, fts_hits=[])
    engine = _engine({"prose": _QueryClient()}, store)

    execution = engine.search_detailed("needle", mode="hybrid")

    assert execution.mode == "vector"
    assert execution.score_type == "vector_normalized"
    assert execution.degraded is False
    assert store.search_all_calls == 1
    assert store.search_all_fts_hits == []


@pytest.mark.parametrize("fts_available", [False, True])
@pytest.mark.parametrize("score", [0.0, -0.5])
def test_single_engine_hybrid_labels_unnormalized_scores_as_cosine(
    monkeypatch: pytest.MonkeyPatch, fts_available: bool, score: float,
) -> None:
    store = _DetailedTestStore(fts_available=fts_available, fts_hits=[])
    result = replace(store._result(), score=score)
    monkeypatch.setattr(store, "search_all", lambda *args, **kwargs: [result])
    execution = _engine({"prose": _QueryClient()}, store).search_detailed("needle", mode="hybrid")
    assert execution.hits == [result]
    assert execution.score_type == "cosine"


def test_filtered_single_engine_hybrid_preserves_boosted_fts_budget() -> None:
    store = _DetailedTestStore(fts_available=True)
    engine = _engine({"prose": _QueryClient()}, store)

    engine.search_detailed(
        "needle",
        mode="hybrid",
        limit=1,
        source="fixture:source",
    )

    assert store.fts_limits == [200]


def test_filtered_single_engine_hybrid_does_not_double_expand_vector_budget() -> None:
    store = _DetailedTestStore(fts_available=True, fts_hits=[])
    engine = _engine({"prose": _QueryClient()}, store)

    engine.search_detailed(
        "needle",
        mode="hybrid",
        limit=1,
        source="fixture:source",
    )

    assert store.search_all_limits == [1]
    assert store.search_all_fts_hits == []


def test_strict_multi_vector_search_uses_rank_fusion() -> None:
    store = _DetailedTestStore(fts_available=False)
    engine = _engine(
        {"code": _QueryClient(), "prose": _QueryClient()},
        store,
    )

    execution = engine.search_detailed("needle", mode="vector")

    assert execution.mode == "vector"
    assert execution.score_type == "rrf_normalized"
    assert store.search_all_calls == 1


def test_two_engine_hybrid_without_fts_hits_reports_multi_vector() -> None:
    store = _DetailedTestStore(fts_available=True, fts_hits=[])
    engine = _engine(
        {"code": _QueryClient(), "prose": _QueryClient()},
        store,
    )

    execution = engine.search_detailed("needle", mode="hybrid")

    assert execution.mode == "multi_vector"
    assert execution.score_type == "rrf_normalized"
    assert execution.degraded is False
    assert execution.degradation_reason is None
    assert store.search_all_calls == 1


class _StaleFtsDomain:
    def require_fts(self, content: object) -> bool:
        return False

    def read(self, db: object) -> object:
        return nullcontext()


def test_source_domain_fts_coverage_overrides_cached_availability() -> None:
    store = _DetailedTestStore(fts_available=True)
    setattr(store, "_source_domain", _StaleFtsDomain())
    engine = _engine({"prose": _QueryClient()}, store)

    assert engine._fts_available() is False
    execution = engine.search_detailed("needle", mode="hybrid")
    assert execution.mode == "vector"
    assert execution.score_type == "vector_normalized"


class _BrokenFtsDomain(_StaleFtsDomain):
    def require_fts(self, content: object) -> bool:
        raise SourceLayoutError("source-aware FTS is stale")


def test_source_domain_fts_coverage_error_is_not_suppressed() -> None:
    store = _DetailedTestStore(fts_available=True)
    setattr(store, "_source_domain", _BrokenFtsDomain())
    client = _QueryClient()
    engine = _engine({"prose": client}, store)

    with pytest.raises(SourceLayoutError, match="source-aware FTS is stale"):
        engine.search_detailed("needle", mode="hybrid")
    assert client.calls == 0


def test_legacy_search_preserves_empty_unknown_model_and_fallback_behavior() -> None:
    store = _DetailedTestStore(fts_error=RuntimeError("FTS failure"))
    engine = _engine({"prose": _QueryClient(unavailable=True)}, store)
    assert engine.search("needle", model="missing") == []
    assert engine.search("needle") == []


def test_hybrid_partial_engine_failure_reports_degradation() -> None:
    store = _DetailedTestStore(fts_available=True)
    engine = _engine(
        {
            "code": _QueryClient(unavailable=True),
            "prose": _QueryClient(),
        },
        store,
    )

    execution = engine.search_detailed("needle", mode="hybrid")

    assert [hit.chunk_id for hit in execution.hits] == ["hybrid"]
    assert execution.mode == "hybrid"
    assert execution.score_type == "rrf_normalized"
    assert execution.degraded is True
    assert execution.degradation_reason == "partial_engine_failure"
    assert execution.used_engines == ["prose"]
    assert execution.unavailable_engines == ["code"]


def test_hybrid_without_fts_reports_normalized_vector() -> None:
    store = _DetailedTestStore(fts_available=False)
    engine = _engine(
        {"prose": _QueryClient()},
        store,
    )

    execution = engine.search_detailed("needle", mode="hybrid")

    assert [hit.chunk_id for hit in execution.hits] == ["hybrid"]
    assert execution.mode == "vector"
    assert execution.score_type == "vector_normalized"
    assert execution.degraded is True
    assert execution.degradation_reason == "fts_unavailable"
    assert execution.used_engines == ["prose"]


def test_invalid_mode_refuses_before_embedding() -> None:
    store = _DetailedTestStore(fts_available=True)
    client = _QueryClient()
    engine = _engine({"prose": client}, store)

    with pytest.raises(ValueError, match="invalid search mode"):
        engine.search_detailed("needle", mode="unexpected")

    assert client.calls == 0
    assert store.fts_calls == 0
    assert store.search_calls == []


def test_strict_fts_unavailable_refuses_before_embedding() -> None:
    store = _DetailedTestStore(fts_available=False)
    client = _QueryClient()
    engine = _engine({"prose": client}, store)

    with pytest.raises(RuntimeError, match="FTS index is not available"):
        engine.search_detailed("needle", mode="fts")

    assert client.calls == 0
    assert store.fts_calls == 0


def test_strict_fts_backend_error_is_propagated() -> None:
    store = _DetailedTestStore(
        fts_available=True,
        fts_error=RuntimeError("FTS backend failure"),
    )
    engine = _engine({"prose": _QueryClient()}, store)

    with pytest.raises(RuntimeError, match="FTS backend failure"):
        engine.search_detailed("needle", mode="fts")


def test_single_engine_hybrid_reuses_fts_hits() -> None:
    store = _DetailedTestStore(fts_available=True)
    engine = _engine({"prose": _QueryClient()}, store)

    execution = engine.search_detailed("needle", mode="hybrid")

    assert execution.mode == "hybrid"
    assert store.fts_calls == 1
    assert store.search_all_calls == 1
    assert store.search_all_fts_hits is not None


def test_strict_vector_unavailable_engine_refuses_fallback() -> None:
    store = _DetailedTestStore(fts_available=True)
    engine = _engine(
        {"prose": _QueryClient(unavailable=True)},
        store,
    )

    with pytest.raises(EngineUnavailableError, match="strict vector search"):
        engine.search_detailed("needle", mode="vector")

    assert store.fts_calls == 0
    assert store.search_calls == []


def test_merge_vector_results_collects_later_model_before_limit() -> None:
    first = SearchResult(
        chunk_id="first",
        score=0.8,
        source="fixture",
        file_path="first.md",
        chunk_type="text",
        language="markdown",
        content="first",
        content_hash="first",
        line_start=1,
        line_end=1,
    )
    later = SearchResult(
        chunk_id="later",
        score=0.9,
        source="fixture",
        file_path="later.md",
        chunk_type="text",
        language="markdown",
        content="later",
        content_hash="later",
        line_start=1,
        line_end=1,
    )

    merged = SearchEngine._merge_vector_results([[first], [later]], limit=1)

    assert [hit.chunk_id for hit in merged] == ["later"]
    assert merged[0].score == 0.9
