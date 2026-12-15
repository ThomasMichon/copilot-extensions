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
