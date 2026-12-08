"""Search engine - query-time semantic search.

Provides CLI-oriented search using MultiModelStore and per-model
engine clients.  For API search, see ``agent_index.server.app.search``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from agent_index.store.source_layout import source_read

if TYPE_CHECKING:
    from agent_index_engine.query_embedder import InProcessQueryEmbedder

    from agent_index.engine.client import EngineClient
    from agent_index.index_config import IndexConfig
    from agent_index.store.multi_model_store import MultiModelStore
    from agent_index.store.store import SearchResult

logger = logging.getLogger(__name__)

_FILTER_CANDIDATE_BOOST = 4


@dataclass(frozen=True)
class SearchExecution:
    """One truthful search execution and the route that produced it."""

    hits: list[SearchResult]
    mode: str
    score_type: str
    degraded: bool = False
    degradation_reason: str | None = None
    used_engines: list[str] = field(default_factory=list)
    unavailable_engines: list[str] = field(default_factory=list)


class SearchEngine:
    """Query-time semantic search over the agent-index index.

    Holds references to per-model query embedders (in-process CPU embedders by
    default, or GPU ``EngineClient``s when ``search_in_process`` is off) and the
    MultiModelStore.  Supports hybrid search across all models.
    """

    def __init__(
        self,
        engine_clients: dict[str, EngineClient | InProcessQueryEmbedder],
        store: MultiModelStore,
    ) -> None:
        self._engine_clients = engine_clients
        self._store = store

    def _fts_available(self) -> bool:
        """Resolve FTS readiness without weakening source-read guards."""
        domain = getattr(self._store, "_source_domain", None)
        if domain is not None:
            content = (self._store._content
                       if hasattr(self._store, "_content")
                       else self._store)
            return bool(domain.require_fts(content))
        if hasattr(self._store, "fts_available"):
            return bool(self._store.fts_available)
        # Compatibility with lightweight/legacy stores used by focused callers:
        # if a store exposes FTS retrieval but no availability property, it is
        # safe to attempt FTS and let backend errors propagate.
        return callable(getattr(self._store, "fts_search", None))

    @staticmethod
    def _fts_candidate_limit(
        limit: int,
        *,
        source: str | None,
        repo: str | None,
        labels: list[str] | None,
        camera: list[str] | None,
        voice: list[str] | None,
    ) -> int:
        candidate_limit = max(limit * 5, 50)
        if source or repo or labels or camera or voice:
            candidate_limit *= _FILTER_CANDIDATE_BOOST
        return candidate_limit

    @source_read
    def search_detailed(
        self,
        query: str,
        *,
        limit: int = 10,
        source: str | None = None,
        language: str | None = None,
        file_path_glob: str | None = None,
        repo: str | None = None,
        labels: list[str] | None = None,
        camera: list[str] | None = None,
        voice: list[str] | None = None,
        model: str | None = None,
        mode: str = "hybrid",
    ) -> SearchExecution:
        """Run an explicit search mode and report the actual execution quality."""
        from agent_index.engine.client import EngineUnavailableError

        if mode not in ("vector", "fts", "hybrid"):
            raise ValueError("invalid search mode")

        if mode == "fts":
            if not self._fts_available():
                raise RuntimeError("FTS index is not available")
            hits = self._store.fts_search(
                query,
                limit=limit,
                source=source,
                language=language,
                file_path_glob=file_path_glob,
                repo=repo,
                labels=labels,
                camera=camera,
                voice=voice,
            )
            return SearchExecution(
                hits=hits,
                mode="fts",
                score_type="bm25",
            )

        target_models = [model] if model else list(self._engine_clients)
        unknown = [model_id for model_id in target_models
                   if model_id not in self._engine_clients]
        if unknown:
            raise ValueError(
                f"Unknown model: {unknown[0]}. "
                f"Available: {list(self._engine_clients)}"
            )

        vectors = {}
        unavailable: list[str] = []
        for model_id in target_models:
            client = self._engine_clients.get(model_id)
            if client is None:
                continue
            try:
                vectors[model_id] = client.embed_query(query)
                # Record successful query embedding separately from configured
                # engines, so degraded and unavailable replies stay truthful.
            except EngineUnavailableError:
                logger.warning("Engine for model '%s' unavailable", model_id)
                unavailable.append(model_id)

        used = list(vectors)
        if mode == "vector":
            if not vectors:
                raise EngineUnavailableError(
                    "No vector engines available for strict vector search"
                )
            if len(vectors) > 1:
                hits = self._store.search_all(
                    vectors,
                    query,
                    limit=limit,
                    source=source,
                    language=language,
                    file_path_glob=file_path_glob,
                    repo=repo,
                    labels=labels,
                    camera=camera,
                    voice=voice,
                    fts_hits=[],
                )
                return SearchExecution(
                    hits=hits,
                    mode="vector",
                    score_type="rrf_normalized",
                    degraded=bool(unavailable),
                    degradation_reason="partial_engine_failure" if unavailable else None,
                    used_engines=used,
                    unavailable_engines=unavailable,
                )
            result_lists = [
                self._store.search(
                    model_id,
                    vector,
                    limit=limit,
                    source=source,
                    language=language,
                    file_path_glob=file_path_glob,
                    repo=repo,
                    labels=labels,
                    camera=camera,
                    voice=voice,
                )
                for model_id, vector in vectors.items()
            ]
            hits = self._merge_vector_results(result_lists, limit)
            return SearchExecution(
                hits=hits,
                mode="vector",
                score_type="cosine",
                degraded=bool(unavailable),
                degradation_reason="partial_engine_failure" if unavailable else None,
                used_engines=used,
                unavailable_engines=unavailable,
            )

        fts_available = self._fts_available()
        degraded: bool = False
        degradation_reason: str | None = None

        if not vectors:
            if fts_available and (unavailable or not target_models):
                lexical = self._store.fts_search(
                    query,
                    limit=limit,
                    source=source,
                    language=language,
                    file_path_glob=file_path_glob,
                    repo=repo,
                    labels=labels,
                    camera=camera,
                    voice=voice,
                )
                return SearchExecution(
                    hits=lexical,
                    mode="fts_fallback",
                    score_type="bm25",
                    degraded=True,
                    degradation_reason="all_engines_unavailable_fts_fallback",
                    used_engines=[],
                    unavailable_engines=target_models,
                )
            raise EngineUnavailableError(
                "No embedding engines available"
                + (" and FTS index is not built" if not fts_available else "")
            )

        if fts_available:
            if len(vectors) == 1:
                candidate_limit = self._fts_candidate_limit(
                    limit,
                    source=source,
                    repo=repo,
                    labels=labels,
                    camera=camera,
                    voice=voice,
                )
                fts_hits = self._store.fts_search(
                    query,
                    limit=candidate_limit,
                    source=source,
                    language=language,
                    file_path_glob=file_path_glob,
                    repo=repo,
                    labels=labels,
                    camera=camera,
                    voice=voice,
                )
                if fts_hits:
                    hits = self._store.search_all(
                        vectors,
                        query,
                        limit=limit,
                        source=source,
                        language=language,
                        file_path_glob=file_path_glob,
                        repo=repo,
                        labels=labels,
                        camera=camera,
                        voice=voice,
                        fts_hits=[
                            (hit.chunk_id, hit.score)
                            for hit in fts_hits
                        ],
                    )
                    actual_mode = "hybrid"
                    score_type = "rrf_normalized"
                else:
                    model_id, vector = next(iter(vectors.items()))
                    hits = self._store.search(
                        model_id,
                        vector,
                        limit=limit,
                        source=source,
                        language=language,
                        file_path_glob=file_path_glob,
                        repo=repo,
                        labels=labels,
                        camera=camera,
                        voice=voice,
                    )
                    hits = self._merge_vector_results([hits], limit)
                    actual_mode = "vector"
                    score_type = "cosine"
            else:
                fts_hits = self._store.fts_search(
                    query,
                    limit=self._fts_candidate_limit(
                        limit,
                        source=source,
                        repo=repo,
                        labels=labels,
                        camera=camera,
                        voice=voice,
                    ),
                    source=source,
                    language=language,
                    file_path_glob=file_path_glob,
                    repo=repo,
                    labels=labels,
                    camera=camera,
                    voice=voice,
                )
                if fts_hits:
                    hits = self._store.search_all(
                        vectors,
                        query,
                        limit=limit,
                        source=source,
                        language=language,
                        file_path_glob=file_path_glob,
                        repo=repo,
                        labels=labels,
                        camera=camera,
                        voice=voice,
                        fts_hits=[
                            (hit.chunk_id, hit.score)
                            for hit in fts_hits
                        ],
                    )
                    actual_mode = "hybrid"
                    score_type = "rrf_normalized"
                else:
                    hits = self._store.search_all(
                        vectors,
                        query,
                        limit=limit,
                        source=source,
                        language=language,
                        file_path_glob=file_path_glob,
                        repo=repo,
                        labels=labels,
                        camera=camera,
                        voice=voice,
                        fts_hits=[],
                    )
                    actual_mode = "multi_vector"
                    score_type = "rrf_normalized"
                    degraded = True
                    degradation_reason = "fts_no_matches"
            if actual_mode == "hybrid":
                degraded = bool(unavailable)
                degradation_reason = (
                    "partial_engine_failure" if unavailable else None
                )
            elif actual_mode == "vector":
                degraded = bool(unavailable)
                degradation_reason = (
                    "partial_engine_failure" if unavailable else None
                )
        else:
            result_lists = [
                self._store.search(
                    model_id,
                    vector,
                    limit=limit,
                    source=source,
                    language=language,
                    file_path_glob=file_path_glob,
                    repo=repo,
                    labels=labels,
                    camera=camera,
                    voice=voice,
                )
                for model_id, vector in vectors.items()
            ]
            hits = self._merge_vector_results(result_lists, limit)
            actual_mode = "multi_vector"
            score_type = "cosine"
            degraded = True
            degradation_reason = (
                "partial_engine_failure"
                if unavailable
                else "fts_unavailable"
            )

        return SearchExecution(
            hits=hits,
            mode=actual_mode,
            score_type=score_type,
            degraded=degraded,
            degradation_reason=degradation_reason,
            used_engines=used,
            unavailable_engines=unavailable,
        )

    @staticmethod
    def _merge_vector_results(
        result_lists: list[list[SearchResult]],
        limit: int,
    ) -> list[SearchResult]:
        """Merge multi-model vector lists without introducing FTS."""
        from agent_index.store.multi_model_store import _deduplicate_by_content

        by_id: dict[str, SearchResult] = {}
        for results in result_lists:
            for result in results:
                prior = by_id.get(result.chunk_id)
                if prior is None or result.score > prior.score:
                    by_id[result.chunk_id] = result
        ranked = sorted(by_id.values(), key=lambda result: result.score, reverse=True)
        return _deduplicate_by_content(ranked)[:limit]

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        source: str | None = None,
        language: str | None = None,
        file_path_glob: str | None = None,
        repo: str | None = None,
        labels: list[str] | None = None,
        camera: list[str] | None = None,
        voice: list[str] | None = None,
        model: str | None = None,
        mode: str = "hybrid",
    ) -> list[SearchResult]:
        """Preserve the list API while exposing explicit mode through details."""
        return self.search_detailed(
            query,
            limit=limit,
            source=source,
            language=language,
            file_path_glob=file_path_glob,
            repo=repo,
            labels=labels,
            camera=camera,
            voice=voice,
            model=model,
            mode=mode,
        ).hits

    @source_read
    def search_authorized(
        self, query: str, *, families: tuple[str, ...], limit: int = 10,
        language: str | None = None, repo: str | None = None, mode: str = "hybrid",
    ) -> list[SearchResult]:
        from agent_index.store.source_search import search_source_store

        if not families:
            return []
        if mode not in ("vector", "fts", "hybrid"):
            raise ValueError("invalid authorized mode")
        vectors = {
            model: client.embed_query(query)
            for model, client in self._engine_clients.items() if mode != "fts"
        }
        return search_source_store(
            self._store, vectors, query, families=families, limit=limit,
            language=language, repo=repo, include_fts=mode != "vector",
        )

    @source_read
    def find_similar(
        self,
        chunk_id: str,
        *,
        limit: int = 10,
        min_score: float = 0.0,
        source: str | None = None,
        language: str | None = None,
        file_path_glob: str | None = None,
        repo: str | None = None,
        labels: list[str] | None = None,
        camera: list[str] | None = None,
        voice: list[str] | None = None,
    ) -> list[SearchResult]:
        """Find items similar to an already-indexed chunk.

        Reuses the chunk's stored embedding (no query embedding needed), so
        this works even when the embedding engines are offline.  Delegates
        to ``MultiModelStore.find_similar``, which keeps the comparison in
        the chunk's own embedding space and excludes the chunk itself.
        """
        return self._store.find_similar(
            chunk_id,
            limit=limit,
            min_score=min_score,
            source=source,
            language=language,
            file_path_glob=file_path_glob,
            repo=repo,
            labels=labels,
            camera=camera,
            voice=voice,
        )


def create_search_engine(config: IndexConfig | None = None) -> SearchEngine:
    """Create a search engine from config.

    By default (``search_in_process``) the query embedders run in-process on the
    CPU, so CLI/API search is decoupled from the GPU engine; set
    ``AGENT_INDEX_SEARCH_IN_PROCESS=0`` to embed queries via the GPU engine subprocess.
    """
    if config is None:
        from agent_index.index_config import IndexConfig

        config = IndexConfig()

    from agent_index.engine.client import EngineClient
    from agent_index.store.multi_model_store import MultiModelStore

    multi_store = MultiModelStore(
        config.lance_dir, content_table=config.content_table,
    )
    engine_clients: dict[str, EngineClient | InProcessQueryEmbedder] = {}
    for profile in config.model_profiles.values():
        multi_store.register_model(profile)
        if config.search_in_process:
            try:
                from agent_index_engine.query_embedder import InProcessQueryEmbedder
            except ImportError as exc:
                raise RuntimeError(
                    "AGENT_INDEX_SEARCH_IN_PROCESS=1 requires the agent-index-engine "
                    "package (torch/sentence-transformers) installed in this venv "
                    "-- see efforts/active/agent-index-server-package-split. Unset "
                    "it (or leave it 0) to embed queries via the durable engine "
                    "daemon instead."
                ) from exc
            engine_clients[profile.model_id] = InProcessQueryEmbedder(
                profile, device=config.query_device, config=config,
            )
        else:
            engine_clients[profile.model_id] = EngineClient(
                base_url=profile.engine_url,
                query_prefix=profile.query_prefix,
                model_id=profile.model_id,
            )

    return SearchEngine(engine_clients, multi_store)


def run_search(
    *,
    query: str,
    limit: int = 10,
    source: str | None = None,
    language: str | None = None,
    repo: str | None = None,
) -> None:
    """Run a search and print results to stdout (CLI entry point)."""
    from agent_index.index_config import IndexConfig

    config = IndexConfig()
    engine = create_search_engine(config)

    print(f"Searching: {query}")
    if source:
        print(f"  Source: {source}")
    if repo:
        print(f"  Repo: {repo}")
    if language:
        print(f"  Language: {language}")
    print()

    results = engine.search(
        query,
        limit=limit,
        source=source,
        language=language,
        repo=repo,
    )

    if not results:
        print("No results found.")
        return

    for i, r in enumerate(results, 1):
        score_pct = r.score * 100
        print(f"--- Result {i} ({score_pct:.0f}% relevance) ---")
        print(f"  File: {r.file_path}:{r.line_start}-{r.line_end}")
        print(f"  Source: {r.source} | Type: {r.chunk_type} | Lang: {r.language}")
        # Show first 3 lines of content
        lines = r.content.split("\n")
        preview = "\n    ".join(lines[:3])
        if len(lines) > 3:
            preview += f"\n    ... ({len(lines) - 3} more lines)"
        print(f"    {preview}")
        print()
