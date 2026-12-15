"""Focused tests for bounded-window streaming file_batches and inter-batch pacing."""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import numpy as np
import pytest

from agent_index.index_config import IndexConfig
from agent_index.indexing import engine as index_engine
from agent_index.indexing.file_batches import file_batches
from agent_index.indexing.path_index import PathIndex
from agent_index.indexing.work_counts import measure_reindex
from agent_index.sources.base import FileEntry


def _make_entries(count: int) -> list[FileEntry]:
    return [
        FileEntry(
            path=f"src/file_{i}.py",
            content=f"def fn_{i}() -> int:\n    return {i}\n",
            language="python",
            source="test:stream",
        )
        for i in range(count)
    ]


def test_file_batches_streams_generator_in_bounded_lookup_windows(tmp_path: Path) -> None:
    path_index = PathIndex(tmp_path / "paths.db")
    yielded_count = 0

    def _entry_stream() -> Iterator[FileEntry]:
        nonlocal yielded_count
        for entry in _make_entries(10):
            yielded_count += 1
            yield entry

    gen = file_batches(
        _entry_stream(),
        path_index=path_index,
        model_profiles=None,
        stream_batch_size=1,
        force=False,
        resume_since=None,
        chunker_revision="1",
        lookup_window=3,
    )

    first = next(gen)
    assert len(first.checkpoints) == 1
    # Only the first lookup window (3 entries) was pulled from the generator.
    assert yielded_count == 3

    rest = list(gen)
    assert yielded_count == 10
    assert 1 + len(rest) == 10


def test_windowed_streaming_preserves_work_counts(tmp_path: Path) -> None:
    entries = _make_entries(7)
    path_index = PathIndex(tmp_path / "paths.db")

    @measure_reindex
    def _run(window: int) -> dict[str, Any]:
        batches = list(
            file_batches(
                (entry for entry in entries),
                path_index=path_index,
                model_profiles=None,
                stream_batch_size=2,
                force=False,
                resume_since=None,
                chunker_revision="1",
                lookup_window=window,
            )
        )
        return {"batches": len(batches), "files": sum(len(b.checkpoints) for b in batches)}

    small = _run(2)
    large = _run(100)
    small_counts = small["work_counts"]
    large_counts = large["work_counts"]
    assert isinstance(small_counts, dict) and isinstance(large_counts, dict)
    assert small["files"] == large["files"] == 7
    assert small_counts["checkpoint_lookup_keys"] == 7
    assert large_counts["checkpoint_lookup_keys"] == 7
    assert small_counts["files_chunked"] == large_counts["files_chunked"] == 7
    assert small_counts["chunks_generated"] == large_counts["chunks_generated"]


def test_embed_and_store_files_accepts_generator_and_honors_stream_yield(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path_index = PathIndex(tmp_path / "paths.db")
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    monkeypatch.setattr(
        index_engine,
        "_embed_and_store_batch",
        lambda chunks, *args, **kwargs: len(chunks),
    )
    reconciled: list[tuple[str, str]] = []
    store = MagicMock()
    clients: dict[str, Any] = {"code": MagicMock(embed_texts=lambda t: np.ones((len(t), 4)))}

    stored, stored_files = index_engine._embed_and_store_files(
        (entry for entry in _make_entries(4)),
        multi_store=store,
        multi_clients=clients,
        model_profiles=None,
        path_index=path_index,
        reconcile_file=lambda s, p, _k: reconciled.append((s, p)),
        stream_batch_size=1,
        stream_yield_ms=15.0,
    )
    assert stored == 4
    assert len(stored_files) == 4
    assert len(reconciled) == 4
    # 4 batches -> 3 inter-batch yields of 15ms each.
    assert sleeps == [pytest.approx(0.015)] * 3

    # Zero stream_yield_ms performs zero sleeps.
    sleeps.clear()
    stored2, _ = index_engine._embed_and_store_files(
        (entry for entry in _make_entries(2)),
        multi_store=store,
        multi_clients=clients,
        model_profiles=None,
        path_index=path_index,
        reconcile_file=lambda s, p, _k: None,
        stream_batch_size=1,
        stream_yield_ms=0.0,
        force=True,
    )
    assert stored2 == 2
    assert sleeps == []


def test_index_config_stream_yield_env_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_INDEX_STREAM_YIELD_MS", "25")
    assert IndexConfig().stream_yield_ms == 25.0
    monkeypatch.setenv("AGENT_INDEX_STREAM_YIELD_MS", "-5")
    with pytest.raises(ValueError):
        IndexConfig()


def test_zero_chunk_files_flush_within_lookup_window(tmp_path: Path) -> None:
    path_index = PathIndex(tmp_path / "paths.db")
    yielded = 0

    def _empty_stream() -> Iterator[FileEntry]:
        nonlocal yielded
        for i in range(9):
            yielded += 1
            yield FileEntry(
                path=f"empty_{i}.txt",
                content="   \n\n\t ",
                language="text",
                source="test:empty",
            )

    gen = file_batches(
        _empty_stream(),
        path_index=path_index,
        model_profiles=None,
        stream_batch_size=3,
        force=False,
        resume_since=None,
        chunker_revision="1",
        lookup_window=3,
    )
    first = next(gen)
    assert first.chunks == []
    assert len(first.checkpoints) == 3
    assert yielded == 3

    batches = [first, *list(gen)]
    assert yielded == 9
    assert [len(b.checkpoints) for b in batches] == [3, 3, 3]


def test_stream_batch_size_exceeding_lookup_window_does_not_split_batches(tmp_path: Path) -> None:
    path_index = PathIndex(tmp_path / "paths.db")
    entries = _make_entries(10)
    batches = list(
        file_batches(
            (entry for entry in entries),
            path_index=path_index,
            model_profiles=None,
            stream_batch_size=10,
            force=False,
            resume_since=None,
            chunker_revision="1",
            lookup_window=3,
        )
    )
    assert len(batches) == 1
    assert len(batches[0].checkpoints) == 10
    assert len(batches[0].chunks) == 10


def test_prepared_path_paces_outside_store_write_fence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_index.index_config import ModelProfile
    from agent_index.indexing.manifest import CrawlManifest, CrawlStats
    from agent_index.indexing.pending_crawl import PendingCrawls
    from agent_index.indexing.prepared_application import PreparedApplication
    from agent_index.store.multi_model_store import MultiModelStore

    config = IndexConfig(
        data_dir=tmp_path,
        stream_batch_size=1,
        stream_yield_ms=12.0,
        model_profiles={
            "code": ModelProfile("code", "fake/model", dim=4, table_name="vectors_code"),
        },
    )
    store = MultiModelStore(config.lance_dir)
    store.register_model(config.model_profiles["code"])
    paths = PathIndex(tmp_path / "paths.db")
    entries = _make_entries(3)
    manifest = CrawlManifest(
        source="test:stream",
        upserts=entries,
        commit="rev-1",
        stats=CrawlStats(files_scanned=3, files_changed=3),
    )
    PendingCrawls(paths).save(manifest, scope="scope-1", full=False)

    fake_client = MagicMock()
    fake_client.embed_texts.side_effect = lambda texts: np.ones((len(texts), 4), dtype=np.float32)

    prep_sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", prep_sleeps.append)
    prepared = PreparedApplication(
        manifest,
        scope="scope-1",
        config=config,
        paths=paths,
        store=store,
        clients={"code": fake_client},
        full=False,
    )
    assert prepared.batch_count == 3
    # Pacing happens during preparation (outside writer fence): 3 batches -> 2 pauses.
    assert prep_sleeps == [pytest.approx(0.012)] * 2

    # Publishing a prepared manifest must perform ZERO sleeps under the writer fence.
    publish_sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", publish_sleeps.append)
    stored, stored_files = index_engine._embed_and_store_files(
        entries,
        multi_store=store,
        multi_clients={"code": fake_client},
        model_profiles=config.model_profiles,
        path_index=paths,
        reconcile_file=lambda _s, _p, _k: None,
        stream_batch_size=1,
        stream_yield_ms=12.0,
        prepared=prepared,
    )
    assert stored == 3
    assert len(stored_files) == 3
    assert publish_sleeps == []
