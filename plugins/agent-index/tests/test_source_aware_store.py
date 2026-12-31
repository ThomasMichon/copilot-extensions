"""Cold, isolated source-aware domain proofs. No legacy data or live services."""

from __future__ import annotations

import base64
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn, Protocol, cast

import numpy as np
import pytest
from agent_procutil import no_window_kwargs
from numpy.typing import NDArray

from agent_index.chunking.base import Chunk
from agent_index.index_config import IndexConfig, ModelProfile
from agent_index.search.engine import SearchEngine
from agent_index.store.multi_model_store import MultiModelStore
from agent_index.store.source_layout import (
    LAYOUT,
    MARKER,
    SourceDomain,
    SourceLayoutError,
    initialize_source_store,
    validate_source_store,
)

if TYPE_CHECKING:
    from agent_index.engine.client import EngineClient
    from agent_index.indexing.task_store import TaskRecord
    from agent_index.sources.base import SourceConnector

ColdStore = tuple[IndexConfig, MultiModelStore]


def _domain(store: MultiModelStore) -> SourceDomain:
    assert store._source_domain is not None
    return store._source_domain


@pytest.fixture
def cold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ColdStore:
    monkeypatch.setenv("AGENT_INDEX_STORE_LAYOUT", LAYOUT)
    config = IndexConfig(
        data_dir=tmp_path / "isolated", model_profiles={
            "small": ModelProfile("small", "fixture-inference-only", dim=2),
        },
    )
    return config, initialize_source_store(config)


def chunk(
    source: str = "git:alpha", text: str = "needle alpha",
    language: str = "markdown", path: str = "a.md",
) -> Chunk:
    return Chunk(text, path, "text", language, 1, 1, source)


def test_cold_projection_restart_and_unchanged_initialization(cold: ColdStore) -> None:
    config, store = cold
    item = chunk()
    store.upsert("small", [item], np.array([[1, 0]], dtype=np.float32))
    receipt = (config.lance_dir / MARKER).read_bytes()
    again = initialize_source_store(config)
    assert (config.lance_dir / MARKER).read_bytes() == receipt
    row = again.get_vector_table("small")._get_or_create_table().search().limit(1).to_list()[0]
    assert row["source"] == item.source and row["language"] == item.language
    assert row["chunk_id"] == item.chunk_id and row["vector"] == [1.0, 0.0]


def test_path_glob_fts_retains_source_isolation(cold: tuple[IndexConfig, MultiModelStore]) -> None:
    _config, store = cold
    selected = chunk(text="needle searchable primary", path="src/guide.md")
    sibling = chunk("git:beta", "needle searchable sibling", path="src/guide.md")
    store.upsert("small", [selected, sibling], np.array([[1, 0], [1, 0]], dtype=np.float32))
    assert store.ensure_fts_index()
    hits = store.content_store.fts_search(
        "searchable", source="git:alpha", file_path_glob="src/*.md", limit=1,
    )
    assert [chunk_id for chunk_id, _score in hits] == [selected.chunk_id]


def test_legacy_refused_without_mutation_and_unsafe_downgrade(
    cold: ColdStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, _store = cold
    monkeypatch.delenv("AGENT_INDEX_STORE_LAYOUT")
    with pytest.raises(SourceLayoutError):
        MultiModelStore(config.lance_dir)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    sentinel = legacy / "old-data"
    sentinel.write_bytes(b"preserve")
    monkeypatch.setenv("AGENT_INDEX_STORE_LAYOUT", LAYOUT)
    from agent_index.store.source_layout import initialize_source_layout

    with pytest.raises(SourceLayoutError):
        initialize_source_layout(legacy)
    assert list(legacy.iterdir()) == [sentinel] and sentinel.read_bytes() == b"preserve"


def test_kernel_fence_excludes_other_participating_process(cold: ColdStore) -> None:
    config, store = cold
    code = (
        "import sys; from agent_index.store.multi_model_store import MultiModelStore; "
        "from agent_index.store.source_layout import SourceLayoutError; "
        "s=MultiModelStore(sys.argv[1]); "
        "\ntry:\n with s._source_domain.read(s.content_store.db): pass"
        "\nexcept SourceLayoutError:\n raise SystemExit(23)"
    )
    with _domain(store).exclusion():
        result = subprocess.run(  # noqa: S603 -- fixed fixture code, owned store path
            [sys.executable, "-I", "-c", code, str(config.lance_dir)], capture_output=True,
            text=True, timeout=30, check=False, **no_window_kwargs(),
        )
        assert result.returncode == 23, result.stderr


def test_interruption_latches_closed_then_explicit_validation(cold: ColdStore) -> None:
    _config, store = cold
    with pytest.raises(RuntimeError):
        with _domain(store).write(store.content_store.db):
            raise RuntimeError("fixture interruption before effect")
    with pytest.raises(SourceLayoutError):
        with _domain(store).read(store.content_store.db):
            pass
    assert validate_source_store(store)["state"] == "clean"
    with _domain(store).read(store.content_store.db):
        pass


def test_missing_provenance_and_source_changes_fail_closed(cold: ColdStore) -> None:
    _config, store = cold
    with pytest.raises(SourceLayoutError):
        store.upsert_vectors("small", [chunk()], np.array([[1, 0]], dtype=np.float32))
    assert validate_source_store(store)["state"] == "clean"
    original = chunk()
    store.upsert("small", [original], np.array([[1, 0]], dtype=np.float32))
    changed = chunk(source="git:beta")
    object.__setattr__(changed, "chunk_id", original.chunk_id)
    with pytest.raises(SourceLayoutError):
        store.upsert_content([changed])
    validate_source_store(store)
    document = store.get_document("git:alpha", "a.md")
    assert document is not None and document.source == "git:alpha"


def test_native_prefilter_selectors_deletes_and_no_read_mutation(cold: ColdStore) -> None:
    _config, store = cold
    items = [
        chunk(), chunk("git:alpha:commits", "needle commit", path="b.md"),
        chunk("git:alphabet", "needle forbidden prefix", path="c.md"),
        chunk("git:beta", "needle forbidden beta", path="d.md"),
    ]
    store.upsert("small", items, np.array([[0, 1], [0.2, 0.8], [1, 0], [1, 0]],
                                        dtype=np.float32))

    class Inference:
        def embed_query(self, query: str) -> NDArray[np.float32]:
            return np.array([1, 0], dtype=np.float32)

    engine = SearchEngine({"small": cast("EngineClient", Inference())}, store)
    before = _domain(store).receipt()
    result = engine.search_authorized("needle", families=("git:alpha",), mode="vector")
    assert {r.source for r in result} == {"git:alpha", "git:alpha:commits"}
    assert engine.search_authorized("needle", families=(), mode="vector") == []
    assert engine.search_authorized(
        "needle", families=("git:alpha",), language="python", mode="vector",
    ) == []
    assert engine.search_authorized(
        "needle", families=("git:alpha",), repo="beta", mode="vector",
    ) == []
    assert _domain(store).receipt() == before
    store.delete_by_file("git:alpha", "a.md")
    result = engine.search_authorized("needle", families=("git:alpha",), mode="vector")
    assert [r.source for r in result] == ["git:alpha:commits"]


def test_canonical_language_update_preserves_vector_and_updates_selector(cold: ColdStore) -> None:
    _config, store = cold
    before = chunk()
    store.upsert("small", [before], np.array([[1, 0]], dtype=np.float32))
    after = chunk(language="python")
    assert after.chunk_id == before.chunk_id
    store.upsert_content([after])
    row = store.get_vector_table("small")._get_or_create_table().search().limit(1).to_list()[0]
    assert row["source"] == before.source and row["language"] == "python"
    assert row["vector"] == [1.0, 0.0] and row["chunk_id"] == before.chunk_id
    from agent_index.store.source_search import source_predicate

    with pytest.raises(ValueError):
        source_predicate(("git:alpha",), repo="x" * 257)


_FIXTURE_GIT_CONFIG = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
}


def _git_override_names() -> tuple[str, ...]:
    return tuple(name for name in os.environ if name.upper().startswith("GIT_"))


def _fixture_git(repo: Path, *args: str) -> str:
    git = shutil.which("git")
    assert git is not None
    env = os.environ.copy()
    for name in _git_override_names():
        env.pop(name, None)
    env.update(_FIXTURE_GIT_CONFIG)
    result: subprocess.CompletedProcess[str] = subprocess.run(  # noqa: S603 -- owned fixture
        [git, "-C", str(repo), *args], capture_output=True, text=True,
        timeout=10, check=False, env=env, **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def run_git(repo: Path, *args: str) -> None:
    """Run Git against an owned fixture repository without caller overrides."""
    _fixture_git(repo, *args)


def _run_git_worker(task_id: str) -> int:
    from agent_index.indexing.worker import run_worker

    # The in-process worker launches its own Git commands for local sources.
    with pytest.MonkeyPatch.context() as patch:
        for name in _git_override_names():
            patch.delenv(name)
        for name, value in _FIXTURE_GIT_CONFIG.items():
            patch.setenv(name, value)
        return run_worker(task_id)


@pytest.fixture
def poisoned_git_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in _git_override_names():
        monkeypatch.delenv(name)
    redirects = {
        "GIT_DIR": tmp_path / "poisoned.git",
        "GIT_WORK_TREE": tmp_path / "poisoned-worktree",
        "GIT_INDEX_FILE": tmp_path / "poisoned.index",
        "gIt_COMMON_DIR": tmp_path / "poisoned-common",
    }
    for name, target in redirects.items():
        monkeypatch.setenv(name, str(target))
    global_config = tmp_path / "poisoned.gitconfig"
    invalid_config = b"[invalid section\n"
    global_config.write_bytes(invalid_config)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(global_config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "0")
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'user.name=Poisoned'")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "user.email")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "poisoned@example.invalid")
    yield
    assert not any(target.exists() for target in redirects.values())
    assert global_config.read_bytes() == invalid_config


@pytest.mark.usefixtures("poisoned_git_overrides")
def test_run_git_ignores_inherited_overrides(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(repo, "init", "--quiet")
    run_git(repo, "config", "user.name", "Synthetic Fixture")
    run_git(repo, "config", "user.email", "fixture@example.invalid")
    (repo / "guide.md").write_text("Fixture content\n", encoding="utf-8")
    run_git(repo, "add", "--", "guide.md")
    run_git(repo, "commit", "--quiet", "-m", "fixture initial")
    run_git(repo, "cat-file", "-e", "HEAD:guide.md")
    assert _fixture_git(repo, "show", "-s", "--format=%an <%ae> %s", "HEAD") == (
        "Synthetic Fixture <fixture@example.invalid> fixture initial"
    )
    config = (repo / ".git" / "config").read_text(encoding="utf-8")
    assert "name = Synthetic Fixture" in config
    assert "email = fixture@example.invalid" in config


@pytest.mark.timeout(120)
@pytest.mark.parametrize("all_sources", [False, True], ids=["explicit", "all"])
@pytest.mark.usefixtures("poisoned_git_overrides")
def test_real_queued_git_ingestion_incremental_delete_and_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, all_sources: bool,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(repo, "init", "--quiet")
    run_git(repo, "config", "user.name", "Synthetic Fixture")
    run_git(repo, "config", "user.email", "fixture@example.invalid")
    file = repo / "guide.md"
    file.write_text("# Needle\n\nfirst independently ingested document\n", encoding="utf-8")
    run_git(repo, "add", "--", "guide.md")
    run_git(repo, "commit", "--quiet", "-m", "fixture initial")
    data = tmp_path / "data"
    inline = {"role": "host", "corpus": {"sources": [
        {"name": "git:fixture", "type": "git", "_repo_path": str(repo)},
    ]}}
    for key, value in {
        "AGENT_INDEX_STORE_LAYOUT": LAYOUT, "AGENT_INDEX_DATA_DIR": str(data),
        "AGENT_INDEX_HOME": str(tmp_path / "home"), "AGENT_INDEX_SOURCE_MODE": "explicit",
        "AGENT_INDEX_INDEX_ENSURE_ENGINES": "0", "AGENT_INDEX_INDEXER_NICE": "0",
        "AGENT_INDEX_CLUSTER_ENABLED": "0", "AGENT_INDEX_GIT_FETCH": "0",
        "AGENT_INDEX_CONFIG_DATA_B64": (
            base64.urlsafe_b64encode(json.dumps(inline).encode()).decode()
        ),
    }.items():
        monkeypatch.setenv(key, value)
    from agent_index.engine.client import EngineClient
    from agent_index.indexing.task_store import TaskStore

    def inference(self: EngineClient | None, texts: list[str]) -> NDArray[np.float32]:
        vectors = np.zeros((len(texts), 768), dtype=np.float32)
        vectors[:, 0] = 1
        return vectors

    class QueryInference:
        def embed_query(self, query: str) -> NDArray[np.float32]:
            return cast("NDArray[np.float32]", inference(None, [query])[0])

    monkeypatch.setattr(EngineClient, "embed_texts", inference)  # Inference only.
    queue = TaskStore(data / "tasks.db")

    def queued(full: bool) -> None:
        task = queue.enqueue(
            "all" if all_sources else "git:fixture", full=full, trigger_source="fixture",
        )
        claimed = queue.dequeue_next()
        assert claimed is not None and claimed.id == task.id
        assert _run_git_worker(task.id) == 0
        finished = queue.get_task(task.id)
        assert finished is not None and finished.status == "complete"

    # Empty standalone first-touch FTS preparation must not poison the queued writer.
    empty = initialize_source_store(IndexConfig())
    assert empty.ensure_fts_index() is False
    assert _domain(empty).receipt()["state"] == "clean"
    empty.upsert(
        "code", [chunk("monorepo", "staleterm", path="stale.md")],
        inference(None, ["stale"]),
    )
    if all_sources:
        retired = [
            chunk("git:retired", "retiredterm", path="retired.md"),
            chunk("git:repository", "prefixterm", path="prefix.md"),
        ]
        empty.upsert("code", retired, inference(None, ["a", "b"]))
    from agent_index.store.ingestion_index import prepare_ingestion_indices

    # These direct retirement fixtures are outside ordinary ingestion.
    prepare_ingestion_indices(empty, max_rows=3)
    queued(True)
    config = IndexConfig()
    store = initialize_source_store(config)
    initial = store.content_store.get_chunks_for_file("git:repo", "guide.md")
    assert initial
    assert "monorepo" not in store.distinct_sources()
    if all_sources:
        from agent_index.indexing.state import IndexState

        persisted = IndexState.load(config.state_file)
        assert persisted.stored_families["git:fixture"] == "git:repo"
        assert "git:repo:commits" in store.distinct_sources()
        assert "git:retired" not in store.distinct_sources()
        assert "git:repository" not in store.distinct_sources()
    assert _domain(store).receipt()["fts_coverage"]["chunks"] == (
        _domain(store).receipt()["versions"]["chunks"]
    )
    assert store.content_store.fts_search(
        "independently", source="git:repo", file_path_glob="guide.md",
    )
    assert SearchEngine({"code": cast("EngineClient", QueryInference())}, store).search_authorized(
        "independently", families=("git:repo",), mode="hybrid",
    )
    file.write_text("# Needle\n\nreplacement autonomous ingestion\n", encoding="utf-8")
    run_git(repo, "add", "--", "guide.md")
    run_git(repo, "commit", "--quiet", "-m", "fixture update")
    if all_sources:
        store.upsert(
            "code", [chunk("git:retired", "incrementalretired", path="retired.md")],
            inference(None, ["x"]),
        )
        prepare_ingestion_indices(store, max_rows=1)
    queued(False)
    restarted = initialize_source_store(config)
    current = restarted.content_store.get_chunks_for_file("git:repo", "guide.md")
    assert current and any("replacement" in r.content for r in current)
    assert not any("first independently" in r.content for r in current)
    assert _domain(restarted).receipt()["fts_coverage"]["chunks"] == (
        _domain(restarted).receipt()["versions"]["chunks"]
    )
    if all_sources:
        assert "git:retired" not in restarted.distinct_sources()
    assert restarted.content_store.fts_search(
        "replacement", source="git:repo", file_path_glob="guide.md",
    )
    assert restarted.content_store.fts_search(
        "independently", source="git:repo", file_path_glob="guide.md",
    ) == []
    engine = SearchEngine({"code": cast("EngineClient", QueryInference())}, restarted)
    hybrid = engine.search_authorized("replacement", families=("git:repo",), mode="hybrid")
    assert any("replacement autonomous" in row.content for row in hybrid)
    assert all("first independently" not in row.content for row in hybrid)
    queued(False)
    assert {r.chunk_id for r in current} == {
        r.chunk_id for r in restarted.content_store.get_chunks_for_file("git:repo", "guide.md")
    }
    file.unlink()
    run_git(repo, "add", "-u")
    run_git(repo, "commit", "--quiet", "-m", "fixture delete")
    queued(False)
    assert initialize_source_store(config).content_store.get_chunks_for_file(
        "git:repo", "guide.md",
    ) == []
    assert initialize_source_store(config).content_store.fts_search(
        "replacement", source="git:repo", file_path_glob="guide.md",
    ) == []

def test_orphan_out_of_band_and_unknown_layout_stay_closed(cold: ColdStore) -> None:
    config, store = cold
    item = chunk()
    store.upsert("small", [item], np.array([[1, 0]], dtype=np.float32))
    table = store.get_vector_table("small")._get_or_create_table()
    table.update(where=f"chunk_id = '{item.chunk_id}'", values={"source": "git:wrong"})
    with pytest.raises(SourceLayoutError):
        with _domain(store).read(store.content_store.db):
            pass
    with pytest.raises(SourceLayoutError):
        validate_source_store(store)
    marker = config.lance_dir / MARKER
    value = json.loads(marker.read_text(encoding="utf-8"))
    value["protocol"] = 99
    marker.write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(SourceLayoutError):
        MultiModelStore(config.lance_dir)


def test_external_vector_loss_cannot_be_accepted_as_recovery(cold: ColdStore) -> None:
    _config, store = cold
    item = chunk()
    store.upsert("small", [item], np.array([[1, 0]], dtype=np.float32))
    before = _domain(store).receipt()
    table = store.get_vector_table("small")._get_or_create_table()
    table.delete(f"chunk_id = '{item.chunk_id}'")  # Simulated unexplained external writer.
    assert table.count_rows() == 0
    assert store.content_store._get_or_create_table().count_rows() == 1
    with pytest.raises(SourceLayoutError, match="version drift"):
        validate_source_store(store)
    assert _domain(store).receipt() == before
    with pytest.raises(SourceLayoutError):
        store.stats()
    with pytest.raises(SourceLayoutError):
        store.get_document("git:alpha", "a.md")


def test_configured_canonical_gc_retains_cached_and_defers_unknown(
    cold: ColdStore, tmp_path: Path,
) -> None:
    from agent_index.indexing.gc import gc_configured_snapshot
    from agent_index.indexing.path_index import PathIndex
    from agent_index.indexing.state import IndexState

    _config, store = cold
    items = [chunk("git:cached", "cached"), chunk("git:cached:commits", "commit"),
             chunk("git:cachedlookalike", "retire"), chunk("git:removed", "retire too")]
    store.upsert("small", items, np.tile(np.array([[1, 0]], dtype=np.float32), (4, 1)))
    state = IndexState(stored_families={"git:configured-alias": "git:cached"})
    paths = PathIndex(tmp_path / "paths.db")
    deferred = gc_configured_snapshot(
        store, paths, state, configured_names=frozenset({"git:unknown"}), source_aware=True,
    )
    assert deferred["deferred"] == ["git:unknown"] and deferred["purged"] == {}
    result = gc_configured_snapshot(
        store, paths, state, configured_names=frozenset({"git:configured-alias"}),
        source_aware=True,
    )
    assert set(result["purged"]) == {"git:cachedlookalike", "git:removed"}
    assert store.distinct_sources() == {"git:cached", "git:cached:commits"}


class _ConfigureSource(Protocol):
    def __call__(
        self, repo: Path, *, name: str = ..., extra: Sequence[tuple[str, Path]] = ...,
    ) -> None: ...


class _RunSource(Protocol):
    def __call__(self, full: bool = ..., *, source: str = ...) -> tuple[int, TaskRecord]: ...


QueuedSource = tuple[Callable[[str | Path], Path], _ConfigureSource, _RunSource, IndexConfig]


@pytest.fixture
def queued_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> QueuedSource:
    from agent_index.engine.client import EngineClient
    from agent_index.indexing.task_store import TaskStore

    def repository(name: str | Path) -> Path:
        repo = tmp_path / name
        repo.mkdir(parents=True)
        run_git(repo, "init", "--quiet")
        run_git(repo, "config", "user.name", "Synthetic Fixture")
        run_git(repo, "config", "user.email", "fixture@example.invalid")
        for file in ("one.md", "two.md"):
            (repo / file).write_text(f"# Needle\n\n{name} autonomous {file}\n", encoding="utf-8")
        run_git(repo, "add", "--", "one.md", "two.md")
        run_git(repo, "commit", "--quiet", "-m", "fixture")
        return repo

    def configure(
        repo: Path, *, name: str = "git:alias", extra: Sequence[tuple[str, Path]] = (),
    ) -> None:
        inline = {"role": "host", "corpus": {"sources": [
            {"name": alias, "type": "git", "_repo_path": str(path)}
            for alias, path in [(name, repo), *extra]
        ]}}
        monkeypatch.setenv("AGENT_INDEX_CONFIG_DATA_B64",
                           base64.urlsafe_b64encode(json.dumps(inline).encode()).decode())

    data = tmp_path / "data"
    for key, value in {
        "AGENT_INDEX_STORE_LAYOUT": LAYOUT, "AGENT_INDEX_DATA_DIR": str(data),
        "AGENT_INDEX_HOME": str(tmp_path / "home"), "AGENT_INDEX_SOURCE_MODE": "explicit",
        "AGENT_INDEX_INDEX_ENSURE_ENGINES": "0", "AGENT_INDEX_INDEXER_NICE": "0",
        "AGENT_INDEX_CLUSTER_ENABLED": "0", "AGENT_INDEX_GIT_FETCH": "0",
    }.items():
        monkeypatch.setenv(key, value)

    def inference(self: EngineClient, texts: list[str]) -> NDArray[np.float32]:
        vectors = np.zeros((len(texts), 768), dtype=np.float32)
        vectors[:, 0] = 1
        return vectors

    monkeypatch.setattr(EngineClient, "embed_texts", inference)
    configure(repository("old"))
    queue = TaskStore(data / "tasks.db")

    def run(full: bool = False, *, source: str = "all") -> tuple[int, TaskRecord]:
        task = queue.enqueue(source, full=full, trigger_source="fixture")
        claimed = queue.dequeue_next()
        assert claimed is not None and claimed.id == task.id
        code = _run_git_worker(task.id)
        finished = queue.get_task(task.id)
        assert finished is not None
        return code, finished

    return repository, configure, run, IndexConfig()


@pytest.mark.timeout(180)
def test_queued_source_identity_publishes_only_after_success(
    queued_source: QueuedSource, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_index import sources
    from agent_index.engine.client import EngineClient
    from agent_index.indexing.state import IndexState

    repository, configure, run, config = queued_source
    assert run(full=True)[1].status == "complete"
    configure(repository("new"))

    def fail(*args: object, **kwargs: object) -> NoReturn:
        raise RuntimeError("fixture source failure")

    for failure in ("current_commit", "discover", "chunk", "embed"):
        with monkeypatch.context() as patch:
            if failure in ("current_commit", "discover"):
                original_connector = sources.get_connector

                def connector(*args: Any, **kwargs: Any) -> SourceConnector:
                    result = original_connector(*args, **kwargs)
                    patch.setattr(result, failure, fail)
                    return result

                patch.setattr(sources, "get_connector", connector)
            elif failure == "chunk":
                from agent_index import chunking

                class FailingChunker:
                    chunk = staticmethod(fail)

                patch.setattr(chunking, "get_chunker", lambda path: (FailingChunker(), "markdown"))
            elif failure == "embed":
                patch.setattr(EngineClient, "embed_texts", fail)
            code, task = run(full=True)
            assert code == 0 and task.status == "partial", failure
        assert IndexState.load(config.state_file).stored_families == {"git:alias": "git:old"}
        store = initialize_source_store(config)
        assert "git:old" in store.distinct_sources()
        assert store.get_document("git:old", "one.md") is not None
    assert run(full=True)[1].status == "complete"
    assert IndexState.load(config.state_file).stored_families == {"git:alias": "git:new"}
    assert "git:old" not in store.distinct_sources()
    assert "git:new" in store.distinct_sources()
    # Empty/unchanged incremental success preserves the published canonical identity.
    assert run()[1].status == "complete"
    assert IndexState.load(config.state_file).stored_families == {"git:alias": "git:new"}


def test_queued_partial_publication_keeps_identity_and_closes_native_serving(
    queued_source: QueuedSource, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_index.indexing.path_index import PathIndex
    from agent_index.indexing.pending_crawl import PendingCrawls
    from agent_index.indexing.state import IndexState

    repository, configure, run, config = queued_source
    assert run(full=True)[1].status == "complete"
    configure(repository("new"))

    def fail(*args: object, **kwargs: object) -> NoReturn:
        raise RuntimeError("fixture uncertain publication")

    monkeypatch.setattr(MultiModelStore, "reconcile_file_chunks", fail)
    code, task = run(full=True)
    assert code == 1 and task.status == "failed"
    state = IndexState.load(config.state_file)
    assert state.stored_families == {"git:alias": "git:old"}
    assert PendingCrawls(PathIndex(config.data_dir / "path_index.db")).sources() == ["git:alias"]
    receipt = json.loads((config.lance_dir / MARKER).read_text())
    assert receipt["state"] == "dirty" and receipt["uncertain_effect"]
    with pytest.raises(SourceLayoutError):
        initialize_source_store(config)


@pytest.mark.timeout(120)
@pytest.mark.parametrize(
    "target", ["cluster", "content-compact", "vector-compact", "configured-gc", "stale-gc"],
)
def test_queued_maintenance_effect_failure_never_completes(
    queued_source: QueuedSource, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], target: str,
) -> None:
    _repository, _configure, run, config = queued_source
    store = initialize_source_store(config)
    effects: list[str] = []
    if target == "cluster":
        from agent_index.store.cluster_store import ClusterStore

        monkeypatch.setenv("AGENT_INDEX_CLUSTER_ENABLED", "1")
        connect = ClusterStore._connect

        class Connection:
            def __init__(self, conn: sqlite3.Connection) -> None:
                self.conn = conn

            def __getattr__(self, name: str) -> Any:
                return getattr(self.conn, name)

            def commit(self) -> None:
                self.conn.commit()
                effects.append("commit")
                if len(effects) == 2:  # Schema commit succeeds, actual replacement commits then fails.
                    raise RuntimeError("fixture cluster committed then failed")

        monkeypatch.setattr(ClusterStore, "_connect", lambda self: Connection(connect(self)))
    elif target.endswith("-gc"):
        # Fault-only retirement row, not ingestion evidence.
        vector = np.zeros((1, 768), dtype=np.float32)
        vector[:, 0] = 1
        store.upsert("code", [chunk("monorepo", "retirement fixture")], vector)
        from agent_index.store.ingestion_index import prepare_ingestion_indices

        prepare_ingestion_indices(store, max_rows=1)
        table = store.content_store._get_or_create_table()
        original_delete = type(table).delete

        def delete(table: Any, predicate: str) -> Any:
            result = original_delete(table, predicate)
            if table.name == "chunks" and "monorepo" in predicate:
                effects.append(table.name)
                raise RuntimeError("fixture GC deletion effected then failed")
            return result

        monkeypatch.setattr(type(table), "delete", delete)
        if target == "stale-gc":
            from agent_index.indexing import gc

            monkeypatch.setattr(gc, "gc_configured_snapshot", lambda *a, **kw: {
                "purged": {}, "kept": [], "chunks_deleted": 0, "dry_run": False,
            })
    else:
        table = store.content_store._get_or_create_table()
        original_optimize = type(table).optimize
        expected = "chunks" if target == "content-compact" else "vectors_code"

        def optimize(table: Any, *args: Any, **kwargs: Any) -> Any:
            result = original_optimize(table, *args, **kwargs)
            if table.name == expected:
                receipt = _domain(store).receipt()
                assert receipt["uncertain_effect"] is True
                assert receipt["operation"] == f"{target}:{expected}"
                if target == "content-compact":
                    assert "chunks" not in receipt.get("fts_coverage", {})
                table.update(values={"indexed_at": 123.0})
                effects.append(table.name)
                raise RuntimeError("fixture optimize effected then failed")
            return result

        monkeypatch.setattr(type(table), "optimize", optimize)
    code, task = run(full=True)
    assert effects and code == 1 and task.status == "failed"
    assert "\nIndexing complete:" not in capsys.readouterr().out
    receipt = _domain(store).receipt()
    assert receipt["state"] == "dirty" and receipt["uncertain_effect"] is True
    assert receipt["operation"].startswith(
        "canonical-delete" if target.endswith("-gc") else target,
    )
    with pytest.raises(SourceLayoutError, match="uncertain effect"):
        validate_source_store(store)
    with pytest.raises(SourceLayoutError):
        store.stats()


def test_compact_success_empty_and_legacy_optional_failure(
    cold: ColdStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _config, store = cold
    store.compact()
    store.upsert("small", [chunk()], np.array([[1, 0]], dtype=np.float32))
    assert store.ensure_fts_index()
    store.compact()
    assert "chunks" not in _domain(store).receipt().get("fts_coverage", {})
    assert store.ensure_fts_index()
    store.compact()
    assert store.ensure_fts_index()
    assert _domain(store).receipt()["state"] == "clean"
    monkeypatch.delenv("AGENT_INDEX_STORE_LAYOUT")
    legacy = MultiModelStore(tmp_path / "legacy")
    table = legacy.content_store._get_or_create_table()

    def fail(*args: object, **kwargs: object) -> NoReturn:
        raise RuntimeError("fixture legacy optimize failure")

    monkeypatch.setattr(type(table), "optimize", fail)
    assert "content" in legacy.compact()


def test_selected_fts_failed_rebuild_is_not_old_index_availability(
    cold: ColdStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_index.store import content_store as content_module

    _config, store = cold
    store.upsert("small", [chunk()], np.array([[1, 0]], dtype=np.float32))
    assert store.ensure_fts_index() is True
    content = store.content_store
    assert content.fts_available is True
    native_run = subprocess.run
    attempts: list[str] = []

    def fail_real_child(argv: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        args = list(argv)
        assert "child_fts_owner" in args[4]
        attempts.append(args[-1])
        args[4] = (
            "import sys; from agent_index.store.source_layout import child_fts_owner;"
            "\nwith child_fts_owner(sys.argv[1],sys.argv[3]):"
            "\n raise RuntimeError('synthetic builder failure')"
        )
        return native_run(args, **kwargs)

    monkeypatch.setattr(content_module.subprocess, "run", fail_real_child)
    store.upsert_content([chunk(path="new.md")])
    content.mark_fts_dirty()
    with pytest.raises(SourceLayoutError, match="FTS preparation failed"):
        content.ensure_fts_index(max_retries=1)
    assert attempts == ["0", "1"]  # Actual incremental and escalated child processes.
    assert content.fts_available is True and content.fts_dirty is True
    receipt = _domain(store).receipt()
    assert receipt["state"] == "dirty" and receipt["uncertain_effect"] is True
    assert "fts_pending" not in receipt  # Children settled; failed effects remain uncertain.
    with pytest.raises(SourceLayoutError):
        validate_source_store(store)
    with pytest.raises(SourceLayoutError):
        store.stats()


def test_empty_selected_fts_is_clean_noop_then_new_index_works(cold: ColdStore) -> None:
    config, store = cold
    before = _domain(store).receipt()
    assert store.ensure_fts_index() is False
    covered = _domain(store).receipt()
    assert covered["state"] == before["state"] == "clean"
    assert covered["versions"] == before["versions"]
    assert covered["fts_coverage"]["chunks"] == covered["versions"]["chunks"]
    assert store.ensure_fts_index() is False
    assert _domain(store).receipt() == covered
    assert "fts_pending" not in before and "uncertain_effect" not in before
    item = chunk()
    store.upsert("small", [item], np.array([[1, 0]], dtype=np.float32))
    assert store.ensure_fts_index() is True
    assert _domain(store).receipt()["state"] == "clean"
    assert initialize_source_store(config).get_document("git:alpha", "a.md") is not None


def test_required_small_scoped_query_and_inference_contract(cold: ColdStore) -> None:
    _config, store = cold
    items = [
        chunk("git:alpha", "needle alpha", path="a.md"),
        chunk("git:alpha:commits", "needle commit", path="b.md"),
        chunk("git:alphabet", "needle lookalike", path="c.md"),
        chunk("git:beta", "needle beta", path="d.md"),
    ]
    store.upsert("small", items, np.array([[1, 0], [0.8, 0.2], [1, 0], [1, 0]],
                                        dtype=np.float32))
    assert store.ensure_fts_index()
    calls: list[str] = []

    class Inference:
        def embed_query(self, query: str) -> NDArray[np.float32]:
            calls.append(query)
            return np.array([1, 0], dtype=np.float32)

    engine = SearchEngine({"small": cast("EngineClient", Inference())}, store)
    for mode in ("vector", "fts", "hybrid"):
        before = len(calls)
        assert engine.search_authorized("needle", families=(), mode=mode) == []
        assert len(calls) == before
        hits = engine.search_authorized("needle", families=("git:alpha",), mode=mode)
        assert {hit.source for hit in hits} == {"git:alpha", "git:alpha:commits"}
        assert len(calls) - before == (0 if mode == "fts" else 1)


def test_stale_fts_and_hybrid_refuse_without_read_mutation(cold: ColdStore) -> None:
    _config, store = cold
    item = chunk(text="oldterm")
    store.upsert("small", [item], np.array([[1, 0]], dtype=np.float32))
    assert store.ensure_fts_index()
    store.upsert("small", [chunk(text="newterm")], np.array([[1, 0]], dtype=np.float32))
    receipt = _domain(store).receipt()
    assert receipt["state"] == "clean" and "chunks" not in receipt.get("fts_coverage", {})
    from agent_index.store.source_search import search_source_store

    cases: tuple[dict[str, NDArray[np.float32]], ...] = (
        {}, {"small": np.array([1, 0], dtype=np.float32)},
    )
    for vectors in cases:
        with pytest.raises(SourceLayoutError, match="FTS is stale"):
            search_source_store(
                store, vectors, "newterm", families=("git:alpha",),
            )
    operations: tuple[Callable[[], object], ...] = (
        lambda: store.fts_search("newterm"),
        lambda: store.search_all({"small": np.array([1, 0], dtype=np.float32)}, "newterm"),
        lambda: store.content_store.fts_search("newterm"),
    )
    for operation in operations:
        with pytest.raises(SourceLayoutError, match="FTS is stale"):
            operation()
    assert _domain(store).receipt() == receipt
    assert store.ensure_fts_index()
    assert _domain(store).receipt()["fts_coverage"]["chunks"] == (
        _domain(store).receipt()["versions"]["chunks"]
    )


@pytest.mark.parametrize("blocked", ["writer", "dirty", "drift"])
def test_all_selected_public_reads_are_fenced(
    cold: ColdStore, blocked: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    from fastapi.testclient import TestClient

    from agent_index.server import build_app
    from agent_index.store.cluster_store import ClusterStore

    config, store = cold
    item = chunk()
    store.upsert("small", [item], np.array([[1, 0]], dtype=np.float32))
    clusters = ClusterStore(config.clusters_db)
    clusters.replace_all([])
    vector = np.array([1, 0], dtype=np.float32)

    class Inference:
        def embed_query(self, query: str) -> NDArray[np.float32]:
            return vector

    engine = SearchEngine({"small": cast("EngineClient", Inference())}, store)
    reads: list[Callable[[], object]] = [
        lambda: engine.search("needle"),
        lambda: store.search_all({"small": vector}, "needle"),
        lambda: store.hybrid_search("small", vector, "needle"),
        lambda: store.search("small", vector),
        lambda: store.find_similar(item.chunk_id),
        lambda: store.get_document("git:alpha", "a.md"),
        lambda: store.content_store.get_by_ids([item.chunk_id]),
        lambda: store.get_vector_table("small").search(vector),
        lambda: store.stats(),
        lambda: store.source_counts(),
        lambda: list(store.iter_item_representations()),
        lambda: clusters.list_clusters(),
        lambda: clusters.stats(),
    ]
    held, release = threading.Event(), threading.Event()
    thread = None
    if blocked == "writer":
        def writer() -> None:
            with _domain(store).write(store.content_store.db):
                held.set()
                assert release.wait(15)
        thread = threading.Thread(target=writer)
        thread.start()
        assert held.wait(5)
    elif blocked == "dirty":
        with pytest.raises(RuntimeError):
            with _domain(store).write(store.content_store.db):
                raise RuntimeError("fixture uncertain ownership")
    else:
        store.get_vector_table("small")._get_or_create_table().update(
            where=f"chunk_id = '{item.chunk_id}'", values={"language": "python"},
        )
    try:
        for read in reads:
            with pytest.raises(SourceLayoutError):
                read()
        from agent_index.search import engine as engine_module

        monkeypatch.setattr(engine_module, "create_search_engine", lambda: engine)
        response = TestClient(build_app()).get("/search", params={"q": "needle"})
        assert response.status_code == 200 and response.json()["available"] is False
        assert response.json()["hits"] == []
    finally:
        release.set()
        if thread is not None:
            thread.join(10)
            assert not thread.is_alive()


@pytest.mark.parametrize("fault", ["vector-add", "canonical-delete"])
def test_uncertain_membership_loss_cannot_be_validated_clean(
    cold: ColdStore, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    _config, store = cold
    item = chunk()
    store.upsert("small", [item], np.array([[1, 0]], dtype=np.float32))
    vt = store.get_vector_table("small")._get_or_create_table()
    canonical = store.content_store._get_or_create_table()

    def fail(*args: object, **kwargs: object) -> NoReturn:
        raise RuntimeError("fixture fault after destructive boundary")

    if fault == "vector-add":
        monkeypatch.setattr(vt, "add", fail)
        with pytest.raises(RuntimeError):
            store.upsert_vectors("small", [item], np.array([[0, 1]], dtype=np.float32))
    else:
        monkeypatch.setattr(canonical, "delete", fail)
        with pytest.raises(RuntimeError):
            store.delete_by_file("git:alpha", "a.md")
    vt.checkout_latest()
    canonical.checkout_latest()
    assert vt.count_rows() == 0 and canonical.count_rows() == 1
    assert _domain(store).receipt()["uncertain_effect"] is True
    with pytest.raises(SourceLayoutError, match="uncertain effect"):
        validate_source_store(store)
    with pytest.raises(SourceLayoutError):
        store.get_document("git:alpha", "a.md")


@pytest.mark.parametrize("weights", [None, (0.5, 4.0)])
def test_full_scope_hybrid_ranking_matches_native_weights(
    cold: ColdStore, monkeypatch: pytest.MonkeyPatch, weights: tuple[float, float] | None,
) -> None:
    from agent_index.store import multi_model_store as native

    config, store = cold
    semantic = chunk(text="authoritative semantic answer", path="semantic.md")
    lexical = chunk(text="needle needle exact lexical answer", path="lexical.md")
    store.upsert("small", [semantic, lexical], np.array([[1, 0], [0, 1]], dtype=np.float32))
    assert store.ensure_fts_index()
    if weights is not None:
        monkeypatch.setenv("AGENT_INDEX_VECTOR_WEIGHT", str(weights[0]))
        monkeypatch.setenv("AGENT_INDEX_FTS_WEIGHT", str(weights[1]))
        import importlib

        importlib.reload(native)
        store = initialize_source_store(config)
        assert store.ensure_fts_index()
    try:
        vector = np.array([1, 0], dtype=np.float32)
        ordinary = store.search_all({"small": vector}, "needle", limit=10)
        from agent_index.store.source_search import search_source_store

        scoped = search_source_store(
            store, {"small": vector}, "needle", families=("git:alpha",), limit=10,
        )
        assert [(h.chunk_id, h.score) for h in scoped] == [
            (h.chunk_id, h.score) for h in ordinary
        ]
    finally:
        if weights is not None:
            monkeypatch.delenv("AGENT_INDEX_VECTOR_WEIGHT")
            monkeypatch.delenv("AGENT_INDEX_FTS_WEIGHT")
            importlib.reload(native)


@pytest.mark.timeout(90)
def test_fts_child_retains_actual_ownership_after_parent_death(cold: ColdStore) -> None:
    config, store = cold
    store.upsert("small", [chunk()], np.array([[1, 0]], dtype=np.float32))
    path = config.lance_dir
    parent = subprocess.Popen(  # noqa: S603 -- fixed owned process fixture
        [sys.executable, "-I", str(Path(__file__).with_name("_source_fts_process.py")),
         "parent", str(path)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, **no_window_kwargs(),
    )

    def wait_file(name: str) -> None:
        deadline = time.monotonic() + 25
        while not (path / name).exists() and time.monotonic() < deadline:
            if parent.poll() is not None and not (path / "builder-ready").exists():
                out, err = parent.communicate(timeout=2)
                pytest.fail(f"owned parent exited before builder readiness: {out} {err}")
            time.sleep(0.05)
        assert (path / name).exists(), name

    try:
        wait_file("builder-ready")
        parent.terminate()  # Only the specific fixture parent; builder stays runner-contained.
        parent.wait(timeout=5)
        for operation in (store.stats, lambda: validate_source_store(store)):
            with pytest.raises(SourceLayoutError):
                operation()
        (path / "release-builder").touch()
        wait_file("builder-finished")
        # Builder no longer writes, but still lives: actual kernel guard remains owned.
        for operation in (store.stats, lambda: validate_source_store(store)):
            with pytest.raises(SourceLayoutError):
                operation()
        (path / "exit-builder").touch()
        deadline = time.monotonic() + 8
        from agent_index.store.source_layout import FTS_LOCK, kernel_lock

        while True:
            try:
                guard = kernel_lock(path / FTS_LOCK)
                guard.close()
                break
            except SourceLayoutError:
                assert time.monotonic() < deadline
                time.sleep(0.05)
        # Parent-death uncertainty is retained, not silently reclassified as clean.
        with pytest.raises(SourceLayoutError, match="uncertain effect"):
            validate_source_store(store)
    finally:
        (path / "release-builder").touch()
        (path / "exit-builder").touch()
        if parent.poll() is None:
            parent.terminate()
        out, err = parent.communicate(timeout=5)
        assert "Traceback" not in out + err or parent.returncode != 0
