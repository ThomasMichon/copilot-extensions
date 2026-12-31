"""Opt-in hosted reads through the actual native store and query engine."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient

from agent_index.chunking.base import Chunk
from agent_index.engine.client import EngineClient, EngineUnavailableError
from agent_index.index_config import IndexConfig, ModelProfile
from agent_index.query_surface import hit_to_dict
from agent_index.search.engine import SearchEngine
from agent_index.server import build_app
from agent_index.store.multi_model_store import MultiModelStore
from agent_index.store.source_layout import LAYOUT, SourceLayoutError, initialize_source_store

pytestmark = [pytest.mark.portfolio_tier("T3"), pytest.mark.effect("filesystem")]

SOURCE = "github:owner/repo:issues"
METADATA = {
    "labels": ["triage,ready", "owner's-note"],
    "camera": ["north", "south"],
    "voice": ["narrator", "editor"],
    "state": "open",
}


def _chunk(
    name: str,
    *,
    source: str = SOURCE,
    language: str = "markdown",
    path: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> Chunk:
    return Chunk(
        f"searchable fixture {name}",
        path or f"docs/guide'{name}.md",
        "text",
        language,
        1,
        1,
        source,
        metadata=METADATA.copy() if metadata is None else metadata,
    )


@pytest.mark.parametrize("source_aware", [False, True], ids=["legacy", "source-aware"])
def test_hosted_native_selectors_and_metadata_match_direct_core(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_aware: bool,
) -> None:
    from agent_index.search import engine as search_engine

    monkeypatch.setenv("AGENT_INDEX_STORE_LAYOUT", LAYOUT if source_aware else "")
    monkeypatch.setenv("AGENT_INDEX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AGENT_INDEX_DATA_DIR", str(tmp_path / "data"))
    profiles = {
        model: ModelProfile(model, "fixture", table_name=f"vectors_{model}", dim=2)
        for model in ("first", "second")
    }
    config = IndexConfig(data_dir=tmp_path / "data", model_profiles=profiles)
    if source_aware:
        store = initialize_source_store(config)
    else:
        store = MultiModelStore(config.lance_dir)
        for profile in profiles.values():
            store.register_model(profile)
    seed = _chunk("seed", path="seed/start.md")
    selected = _chunk("selected")
    chunks = [
        seed,
        selected,
        _chunk("source", source="github:owner/repo:commits"),
        _chunk("repo", source="github:other/repo:issues"),
        _chunk("language", language="python"),
        _chunk("path", path="src/elsewhere.md"),
        _chunk("labels", metadata={**METADATA, "labels": ["triage", "ready"]}),
        _chunk("camera", metadata={**METADATA, "camera": "east"}),
        _chunk("voice", metadata={**METADATA, "voice": ["spectator"]}),
    ]
    vectors = np.array([[1.0, 0.0], *([[0.8, 0.6]] * (len(chunks) - 1))], dtype=np.float32)
    store.upsert("first", chunks, vectors)
    other_model = _chunk("other-model")
    store.upsert("second", [other_model], np.array([[1.0, 0.0]], dtype=np.float32))
    assert store.ensure_fts_index()
    embeddings: list[str] = []

    def embed_query(self: EngineClient, query: str) -> np.ndarray[Any, Any]:
        embeddings.append(query)
        return np.array([1.0, 0.0], dtype=np.float32)

    monkeypatch.setattr(EngineClient, "embed_query", embed_query)
    engine = SearchEngine(
        {
            model: EngineClient(base_url="http://fixture.invalid", model_id=model)
            for model in profiles
        },
        store,
    )
    monkeypatch.setattr(search_engine, "create_search_engine", lambda: engine)
    http = TestClient(build_app())  # No lifespan, runner, service or model provisioning.
    database = store.content_store.db
    versions = {name: database.open_table(name).version for name in database.list_tables().tables}
    domain = store._source_domain
    receipt = domain.receipt() if domain is not None else None
    filters: dict[str, Any] = {
        "limit": 1,
        "source": SOURCE,
        "language": "markdown",
        "repo": "owner/repo",
        "file_path_glob": "docs/guide'*.md",
        "labels": ["missing", "triage,ready"],
        "camera": ["missing", "north"],
        "voice": ["missing", "editor"],
    }

    for operation in ("search", "similar"):
        term = "searchable" if operation == "search" else seed.chunk_id
        selectors: dict[str, Any] = dict(filters)
        selectors["model" if operation == "search" else "min_score"] = (
            "first" if operation == "search" else 0.5
        )
        direct = engine.search if operation == "search" else engine.find_similar
        expected = direct(term, **selectors)
        assert [hit.chunk_id for hit in expected] == [selected.chunk_id]
        body = {
            "query_contract_version": 1,
            "include_metadata": True,
            "query" if operation == "search" else "chunk_id": term,
            **selectors,
        }
        before = len(embeddings)
        response = http.post(f"/{operation}", json=body)
        assert response.status_code == 200
        payload = response.json()
        assert payload["available"] is True and payload["query_contract_version"] == 1
        assert payload["hits"] == [hit_to_dict(hit, include_metadata=True) for hit in expected]
        assert payload["hits"][0]["metadata"] == METADATA
        assert len(embeddings) - before == int(operation == "search")
        for field, absent in (
            ("source", "github:absent/repo"),
            ("repo", "owner/absent"),
            ("language", "absent"),
            ("file_path_glob", "absent/*.md"),
            ("labels", ["absent"]),
            ("camera", ["absent"]),
            ("voice", ["absent"]),
            *((("model", "absent"),) if operation == "search" else (("min_score", 2.0),)),
        ):
            refused = http.post(f"/{operation}", json={**body, field: absent}).json()
            assert refused["available"] is True and refused["hits"] == [], (operation, field)

    assert {
        name: database.open_table(name).version for name in database.list_tables().tables
    } == versions
    if domain is not None:
        assert domain.receipt() == receipt


def test_strict_multi_vector_reads_source_aware_store_without_fts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_INDEX_STORE_LAYOUT", LAYOUT)
    profiles = {
        model: ModelProfile(model, "fixture", table_name=f"vectors_{model}", dim=2)
        for model in ("first", "second")
    }
    config = IndexConfig(data_dir=tmp_path / "data", model_profiles=profiles)
    store = initialize_source_store(config)
    chunks = [_chunk("first"), _chunk("second")]
    for model, chunk in zip(profiles, chunks):
        store.upsert(model, [chunk], np.array([[1.0, 0.0]], dtype=np.float32))
    vector = np.array([1.0, 0.0], dtype=np.float32)
    monkeypatch.setattr(EngineClient, "embed_query", lambda self, query: vector)
    engine = SearchEngine(
        {model: EngineClient(base_url="http://fixture.invalid", model_id=model)
         for model in profiles},
        store,
    )
    assert store._source_domain is not None
    before = store._source_domain.receipt()
    with pytest.raises(SourceLayoutError):
        store.search_all({model: vector for model in profiles}, "fixture")
    result = engine.search_detailed("fixture", mode="vector")
    assert {hit.chunk_id for hit in result.hits} == {chunk.chunk_id for chunk in chunks}
    assert result.score_type == "rrf_normalized"
    assert store._source_domain.receipt() == before


@pytest.mark.parametrize("drift", [False, True])
def test_detailed_embedding_releases_and_rechecks_source_domain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drift: bool,
) -> None:
    monkeypatch.setenv("AGENT_INDEX_STORE_LAYOUT", LAYOUT)
    profile = ModelProfile("first", "fixture", table_name="vectors_first", dim=2)
    config = IndexConfig(data_dir=tmp_path / "data", model_profiles={"first": profile})
    store = initialize_source_store(config)
    vector = np.array([1.0, 0.0], dtype=np.float32)
    chunk = _chunk("first")
    store.upsert("first", [chunk], np.array([vector]))
    entered, release = Event(), Event()

    def embed_query(self: EngineClient, query: str) -> np.ndarray[Any, Any]:
        entered.set()
        if not release.wait(10):
            raise RuntimeError("embedding was not released")
        return vector

    monkeypatch.setattr(EngineClient, "embed_query", embed_query)
    engine = SearchEngine(
        {"first": EngineClient(base_url="http://fixture.invalid", model_id="first")},
        store,
    )
    domain = store._source_domain
    assert domain is not None
    receipt = domain.receipt

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(engine.search_detailed, "searchable", mode="vector")
        try:
            assert entered.wait(10)
            assert [hit.chunk_id for hit in store.search("first", vector)] == [chunk.chunk_id]
            if drift:
                monkeypatch.setattr(domain, "receipt", lambda: {**receipt(), "state": "dirty"})
        finally:
            release.set()
        if drift:
            with pytest.raises(SourceLayoutError):
                future.result(timeout=10)
        else:
            assert [hit.chunk_id for hit in future.result(timeout=10).hits] == [chunk.chunk_id]


def test_detailed_fts_preserves_backend_errors_but_legacy_remains_compatible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENT_INDEX_STORE_LAYOUT", raising=False)
    store = MultiModelStore(tmp_path / "lance")
    content = store.content_store
    content._fts_available = True

    class BrokenTable:
        def search(self, *args: object, **kwargs: object) -> None:
            raise RuntimeError("FTS backend failed")

    monkeypatch.setattr(content, "_get_or_create_table", lambda: BrokenTable())
    assert store.fts_search("needle") == []
    with pytest.raises(RuntimeError, match="FTS backend failed"):
        SearchEngine({}, store).search_detailed("needle", mode="fts")


@pytest.mark.parametrize("mode", ["fts", "hybrid"])
@pytest.mark.parametrize("facet", ["labels", "camera", "voice"])
def test_detailed_lexical_filters_before_final_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, facet: str,
) -> None:
    monkeypatch.delenv("AGENT_INDEX_STORE_LAYOUT", raising=False)
    store = MultiModelStore(tmp_path / "lance")
    store.register_model(ModelProfile("first", "fixture", table_name="vectors_first", dim=2))
    decoy = _chunk("decoy", metadata={facet: ["other"]})
    selected = _chunk("selected", metadata={facet: ["wanted"]})
    store.upsert(
        "first", [decoy, selected], np.array([[1.0, 0.0], [1.0, 0.0]], dtype=np.float32),
    )
    content = store.content_store
    content._fts_available = True
    limits: list[int] = []

    def lexical(query: str, *, limit: int, **kwargs: Any) -> list[tuple[str, float]]:
        limits.append(limit)
        return [(decoy.chunk_id, 2.0), (selected.chunk_id, 1.0)][:limit]

    def unavailable(self: EngineClient, query: str) -> np.ndarray[Any, Any]:
        raise EngineUnavailableError("fixture unavailable")

    monkeypatch.setattr(content, "fts_search", lexical)
    monkeypatch.setattr(EngineClient, "embed_query", unavailable)
    engine = SearchEngine(
        {"first": EngineClient(base_url="http://fixture.invalid", model_id="first")},
        store,
    )
    filters: dict[str, Any] = {facet: ["wanted"]}
    result = engine.search_detailed("searchable", mode=mode, limit=1, **filters)
    assert [hit.chunk_id for hit in result.hits] == [selected.chunk_id]
    assert limits == [200]


@pytest.mark.parametrize("model_count", [1, 2])
@pytest.mark.parametrize("mode", ["fts", "vector", "hybrid"])
def test_detailed_search_preserves_legacy_hydration_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model_count: int, mode: str,
) -> None:
    monkeypatch.delenv("AGENT_INDEX_STORE_LAYOUT", raising=False)
    store = MultiModelStore(tmp_path / "lance")
    models = ("first", "second")[:model_count]
    vector = np.array([1.0, 0.0], dtype=np.float32)
    for model in models:
        store.register_model(ModelProfile(model, "fixture", table_name=f"vectors_{model}", dim=2))
        store.upsert(model, [_chunk(model)], np.array([vector], dtype=np.float32))
    assert store.ensure_fts_index()
    content = store.content_store
    table = content._get_or_create_table()
    assert content.fts_search("searchable")

    class BrokenHydration:
        def search(self, *args: Any, **kwargs: Any) -> Any:
            if not args and not kwargs:
                raise RuntimeError("content hydration failed")
            return table.search(*args, **kwargs)

    monkeypatch.setattr(content, "_get_or_create_table", lambda: BrokenHydration())
    assert store.search("first", vector) == []
    assert store.fts_search("searchable") == []
    monkeypatch.setattr(EngineClient, "embed_query", lambda self, query: vector)
    engine = SearchEngine(
        {model: EngineClient(base_url="http://fixture.invalid", model_id=model)
         for model in models},
        store,
    )
    with pytest.raises(RuntimeError, match="content hydration failed"):
        engine.search_detailed("searchable", mode=mode)


@pytest.mark.parametrize("model_count", [1, 2])
def test_reopened_legacy_fts_is_read_without_rehydrating_lexical_hits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model_count: int,
) -> None:
    monkeypatch.delenv("AGENT_INDEX_STORE_LAYOUT", raising=False)
    models = ("first", "second")[:model_count]
    profiles = [
        ModelProfile(model, "fixture", table_name=f"vectors_{model}", dim=2)
        for model in models
    ]
    vector = np.array([1.0, 0.0], dtype=np.float32)
    original = MultiModelStore(tmp_path / "lance")
    for profile in profiles:
        original.register_model(profile)
        original.upsert(profile.model_id, [_chunk(profile.model_id)], np.array([vector]))
    assert original.ensure_fts_index()

    reopened = MultiModelStore(tmp_path / "lance")
    for profile in profiles:
        reopened.register_model(profile)
    assert not reopened.fts_available
    database = reopened.content_store.db
    versions = {name: database.open_table(name).version for name in database.list_tables().tables}
    monkeypatch.setattr(EngineClient, "embed_query", lambda self, query: vector)
    engine = SearchEngine(
        {model: EngineClient(base_url="http://fixture.invalid", model_id=model)
         for model in models},
        reopened,
    )
    assert engine.search_detailed("searchable", mode="fts").hits
    calls = 0
    get_by_ids = reopened.content_store.get_by_ids

    def counting_get_by_ids(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        return get_by_ids(*args, **kwargs)

    monkeypatch.setattr(reopened.content_store, "get_by_ids", counting_get_by_ids)
    result = engine.search_detailed("searchable", mode="hybrid")
    assert result.mode == "hybrid" and result.hits
    assert calls == 1 + model_count
    assert not reopened.fts_available
    assert {
        name: database.open_table(name).version for name in database.list_tables().tables
    } == versions


@pytest.mark.parametrize("mode", ["fts", "hybrid"])
def test_reopened_legacy_fts_probe_surfaces_metadata_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    monkeypatch.delenv("AGENT_INDEX_STORE_LAYOUT", raising=False)
    store = MultiModelStore(tmp_path / "lance")
    store.register_model(ModelProfile("first", "fixture", table_name="vectors_first", dim=2))
    store.upsert("first", [_chunk("first")], np.array([[1.0, 0.0]], dtype=np.float32))
    content = store.content_store

    class BrokenMetadata:
        def list_indices(self) -> None:
            raise RuntimeError("index metadata failed")

    assert not content._durable_fts_index_exists(BrokenMetadata())
    monkeypatch.setattr(content.db, "open_table", lambda *args, **kwargs: BrokenMetadata())
    engine = SearchEngine(
        {"first": EngineClient(base_url="http://fixture.invalid", model_id="first")},
        store,
    )
    with pytest.raises(RuntimeError, match="index metadata failed"):
        engine.search_detailed("searchable", mode=mode)


def test_hybrid_without_fts_reuses_bounded_cross_model_fusion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENT_INDEX_STORE_LAYOUT", raising=False)
    store = MultiModelStore(tmp_path / "lance")
    profiles = {
        model: ModelProfile(model, "fixture", table_name=f"vectors_{model}", dim=2)
        for model in ("first", "second")
    }
    for profile in profiles.values():
        store.register_model(profile)
    chunks = [
        _chunk(str(index), source="git:other", path=f"other/{index}.md")
        for index in range(54)
    ]
    selected = _chunk("selected", source="git:keep", path="selected.md")
    chunks.append(selected)
    vectors = np.array([[1.0, 0.0]] * 54 + [[0.8, 0.6]], dtype=np.float32)
    for model in profiles:
        store.upsert(model, chunks, vectors)
    query_vector = np.array([1.0, 0.0], dtype=np.float32)
    monkeypatch.setattr(EngineClient, "embed_query", lambda self, query: query_vector)
    engine = SearchEngine(
        {model: EngineClient(base_url="http://fixture.invalid", model_id=model)
         for model in profiles},
        store,
    )
    expected = store.search_all(
        {model: query_vector for model in profiles},
        "fixture",
        source="git:keep",
        limit=1,
        fts_hits=[],
    )
    actual = engine.search_detailed("fixture", mode="hybrid", source="git:keep", limit=1)
    assert [hit.chunk_id for hit in actual.hits] == [selected.chunk_id]
    assert actual.hits == expected
    assert actual.mode == "multi_vector"
    assert actual.score_type == "rrf_normalized"
    assert actual.degradation_reason == "fts_unavailable"


@pytest.mark.parametrize("with_fts", [False, True])
def test_hybrid_nonpositive_native_cosine_is_labeled_correctly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_fts: bool,
) -> None:
    monkeypatch.delenv("AGENT_INDEX_STORE_LAYOUT", raising=False)
    store = MultiModelStore(tmp_path / "lance")
    store.register_model(ModelProfile("first", "fixture", table_name="vectors_first", dim=2))
    store.upsert("first", [_chunk("first")], np.array([[-1.0, 0.0]], dtype=np.float32))
    if with_fts:
        assert store.ensure_fts_index()
    monkeypatch.setattr(
        EngineClient, "embed_query", lambda self, query: np.array([1.0, 0.0], dtype=np.float32),
    )
    engine = SearchEngine(
        {"first": EngineClient(base_url="http://fixture.invalid", model_id="first")},
        store,
    )
    result = engine.search_detailed("absent-lexical-term", mode="hybrid")
    assert result.hits and result.hits[0].score < 0
    assert result.score_type == "cosine"


def test_strict_vector_deduplicates_before_the_final_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENT_INDEX_STORE_LAYOUT", raising=False)
    store = MultiModelStore(tmp_path / "lance")
    profile = ModelProfile("first", "fixture", table_name="vectors_first", dim=2)
    store.register_model(profile)
    chunks = [
        Chunk("duplicate", f"{index}.md", "text", "markdown", 1, 1, "git:repo")
        for index in range(2)
    ]
    distinct = Chunk("distinct", "distinct.md", "text", "markdown", 1, 1, "git:repo")
    chunks.append(distinct)
    vectors = np.array([[1.0, 0.0], [0.99, 0.1], [0.8, 0.6]], dtype=np.float32)
    store.upsert("first", chunks, vectors)
    query_vector = np.array([1.0, 0.0], dtype=np.float32)
    monkeypatch.setattr(EngineClient, "embed_query", lambda self, query: query_vector)
    engine = SearchEngine(
        {"first": EngineClient(base_url="http://fixture.invalid", model_id="first")},
        store,
    )
    result = engine.search_detailed("fixture", mode="vector", limit=2)
    assert len(result.hits) == 2
    assert distinct.chunk_id in {hit.chunk_id for hit in result.hits}


@pytest.mark.parametrize("model_count", [1, 2])
@pytest.mark.parametrize("mode", ["vector", "hybrid"])
def test_detailed_search_propagates_native_vector_read_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model_count: int, mode: str,
) -> None:
    monkeypatch.delenv("AGENT_INDEX_STORE_LAYOUT", raising=False)
    store = MultiModelStore(tmp_path / "lance")
    models = ("first", "second")[:model_count]
    for model in models:
        store.register_model(ModelProfile(model, "fixture", table_name=f"vectors_{model}", dim=2))
        store.upsert(model, [_chunk(model)], np.array([[1.0, 0.0]], dtype=np.float32))
    vector = np.array([1.0, 0.0], dtype=np.float32)
    monkeypatch.setattr(EngineClient, "embed_query", lambda self, query: vector)

    class BrokenQuery:
        def metric(self, metric: str) -> BrokenQuery:
            return self

        def limit(self, limit: int) -> BrokenQuery:
            return self

        def to_list(self) -> list[dict[str, Any]]:
            raise RuntimeError("vector backend failed")

    class BrokenTable:
        def search(self, value: list[float]) -> BrokenQuery:
            return BrokenQuery()

    monkeypatch.setattr(
        store.get_vector_table("first"), "_get_or_create_table", lambda: BrokenTable()
    )
    assert store.search("first", vector) == []
    engine = SearchEngine(
        {model: EngineClient(base_url="http://fixture.invalid", model_id=model)
         for model in models},
        store,
    )
    with pytest.raises(RuntimeError, match="vector backend failed"):
        engine.search_detailed("fixture", mode=mode)


@pytest.mark.parametrize("source_aware", [False, True], ids=["legacy", "source-aware"])
def test_hosted_v2_search_modes_and_degradation_match_native_core(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_aware: bool,
) -> None:
    from agent_index.search import engine as search_engine

    monkeypatch.setenv("AGENT_INDEX_STORE_LAYOUT", LAYOUT if source_aware else "")
    monkeypatch.setenv("AGENT_INDEX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AGENT_INDEX_DATA_DIR", str(tmp_path / "data"))
    profile = ModelProfile("first", "fixture", table_name="vectors_first", dim=2)
    config = IndexConfig(data_dir=tmp_path / "data", model_profiles={"first": profile})
    if source_aware:
        store = initialize_source_store(config)
    else:
        store = MultiModelStore(config.lance_dir)
        store.register_model(profile)
    selected = _chunk("selected")
    store.upsert("first", [selected], np.array([[1.0, 0.0]], dtype=np.float32))
    assert store.ensure_fts_index()
    vector = np.array([1.0, 0.0], dtype=np.float32)
    monkeypatch.setattr(EngineClient, "embed_query", lambda self, query: vector)
    engine = SearchEngine(
        {"first": EngineClient(base_url="http://fixture.invalid", model_id="first")},
        store,
    )
    monkeypatch.setattr(search_engine, "create_search_engine", lambda: engine)
    http = TestClient(build_app())
    database = store.content_store.db
    versions = {name: database.open_table(name).version for name in database.list_tables().tables}
    domain = store._source_domain
    receipt = domain.receipt() if domain is not None else None

    for mode, expected_score_type, expected_engines in (
        ("hybrid", "rrf_normalized", ["first"]),
        ("vector", "cosine", ["first"]),
        ("fts", "bm25", []),
    ):
        response = http.post(
            "/search",
            json={
                "query_contract_version": 2,
                "query": "searchable",
                "mode": mode,
                "include_metadata": True,
            },
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["query_contract_version"] == 2
        assert payload["available"] is True
        assert [hit["chunk_id"] for hit in payload["hits"]] == [selected.chunk_id]
        assert payload["hits"][0]["metadata"] == METADATA
        assert payload["execution"] == {
            "mode": mode,
            "score_type": expected_score_type,
            "degraded": False,
            "degradation_reason": None,
            "used_engines": expected_engines,
            "unavailable_engines": [],
        }

    def down(self: EngineClient, query: str) -> np.ndarray[Any, Any]:
        raise EngineUnavailableError("fixture down")

    monkeypatch.setattr(EngineClient, "embed_query", down)
    fallback = http.post(
        "/search",
        json={"query_contract_version": 2, "query": "searchable", "mode": "hybrid"},
    ).json()
    assert fallback["query_contract_version"] == 2 and fallback["available"] is True
    assert fallback["execution"] == {
        "mode": "fts_fallback",
        "score_type": "bm25",
        "degraded": True,
        "degradation_reason": "all_engines_unavailable_fts_fallback",
        "used_engines": [],
        "unavailable_engines": ["first"],
    }
    strict_fail = http.post(
        "/search",
        json={"query_contract_version": 2, "query": "searchable", "mode": "vector"},
    ).json()
    assert strict_fail["query_contract_version"] == 2
    assert strict_fail["available"] is False and strict_fail["hits"] == []
    assert "execution" not in strict_fail
    assert "EngineUnavailableError" in strict_fail["error"]
    assert {
        name: database.open_table(name).version for name in database.list_tables().tables
    } == versions
    if domain is not None:
        assert domain.receipt() == receipt
