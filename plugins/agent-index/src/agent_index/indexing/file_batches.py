"""Whole-file chunk batches shared by preparation and ordinary application."""

from __future__ import annotations

import itertools
import logging
import math
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from agent_index.indexing.work_counts import current_counts

if TYPE_CHECKING:
    from agent_index.chunking.base import Chunk
    from agent_index.index_config import ModelProfile
    from agent_index.indexing.path_index import PathIndex
    from agent_index.indexing.runner import ProgressCallback
    from agent_index.sources.base import FileEntry

logger = logging.getLogger(__name__)
Checkpoint = tuple[str, str, str, int]
ResumeIndex = dict[tuple[str, str], tuple[str | None, float]]
DEFAULT_LOOKUP_WINDOW = 256


@dataclass
class FileBatch:
    chunks: list[Chunk]
    checkpoints: list[Checkpoint]


class CountingFileStream:
    """Wrap any ``Iterable[FileEntry]`` to count consumed files without buffering."""

    def __init__(self, files: Iterable[FileEntry]) -> None:
        self._files = files
        self.count = len(files) if isinstance(files, (list, tuple)) else 0

    def __iter__(self) -> Iterator[FileEntry]:
        seen = 0
        for entry in self._files:
            seen += 1
            self.count = seen
            yield entry


def validate_stream_yield_ms(value: float) -> float:
    """Validate optional inter-batch cooperative pause in milliseconds."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0.0
    ):
        raise ValueError("stream_yield_ms must be a finite nonnegative number")
    return float(value)


def pause_between_batches(
    stream_yield_ms: float,
    progress_cb: ProgressCallback | None = None,
) -> None:
    """Yield cooperatively between streaming batches outside store write locks."""
    if stream_yield_ms <= 0.0:
        return
    if progress_cb:
        progress_cb.check_cancelled()
    time.sleep(stream_yield_ms / 1000.0)


def file_batches(
    files: Iterable[FileEntry], *, path_index: PathIndex,
    model_profiles: dict[str, ModelProfile] | None,
    stream_batch_size: int, force: bool, resume_since: float | None,
    chunker_revision: str, progress_cb: ProgressCallback | None = None,
    resume_index: ResumeIndex | None = None,
    lookup_window: int = DEFAULT_LOOKUP_WINDOW,
) -> Iterator[FileBatch]:
    """Stream bounded whole-file chunk batches without upfront corpus materialization.

    When ``resume_index`` is omitted, checkpoint rows are looked up in bounded
    ``lookup_window`` slices so generators of ``FileEntry`` stream through
    chunking and storage with O(lookup_window + stream_batch_size) peak memory.
    Zero-chunk files are bounded by ``lookup_window`` pending checkpoints so
    empty/whitespace streams never accumulate unbounded metadata in memory.
    """
    from agent_index.chunking import get_chunker
    from agent_index.indexing.fingerprints import file_fingerprint
    from agent_index.store.content_mutations import coalesce_chunks

    if stream_batch_size < 1:
        raise ValueError("Embedding batch size must be positive")
    if isinstance(lookup_window, bool) or not isinstance(lookup_window, int) or lookup_window < 1:
        raise ValueError("Checkpoint lookup window must be a positive integer")
    counts = current_counts()
    iterator = iter(files)
    batch = FileBatch([], [])

    max_pending_checkpoints = max(stream_batch_size, lookup_window)

    def _process_window(window: list[FileEntry], index: ResumeIndex) -> Iterator[FileBatch]:
        nonlocal batch
        for entry in window:
            if progress_cb:
                progress_cb.check_cancelled()
            fingerprint = file_fingerprint(
                entry, model_profiles, chunker_revision=chunker_revision
            )
            prior = index.get((entry.source, entry.path))
            if prior is not None and prior[0] == fingerprint and (
                not force or (resume_since is not None and prior[1] >= resume_since)
            ):
                if counts is not None:
                    counts.files_reused += 1
                continue
            chunker, _lang = get_chunker(entry.path)
            try:
                chunks = chunker.chunk(entry.content, entry.path, source=entry.source)
            except Exception:
                logger.warning("Failed to chunk %s", entry.path, exc_info=True)
                raise
            if getattr(entry, "metadata", None):
                chunks = [replace(chunk, metadata=entry.metadata) for chunk in chunks]
            chunks = coalesce_chunks(chunks)
            if counts is not None:
                counts.files_chunked += 1
                counts.chunks_generated += len(chunks)
            batch.chunks.extend(chunks)
            batch.checkpoints.append((entry.source, entry.path, fingerprint, len(chunks)))
            if (
                len(batch.chunks) >= stream_batch_size
                or len(batch.checkpoints) >= max_pending_checkpoints
            ):
                yield batch
                batch = FileBatch([], [])

    if resume_index is not None:
        file_list = list(iterator)
        if counts is not None:
            counts.checkpoint_lookup_keys += len(file_list)
            counts.checkpoint_rows_found += len(resume_index)
        yield from _process_window(file_list, resume_index)
    else:
        while True:
            window = list(itertools.islice(iterator, lookup_window))
            if not window:
                break
            window_index = path_index.get_entries([(entry.source, entry.path) for entry in window])
            if counts is not None:
                counts.checkpoint_lookup_keys += len(window)
                counts.checkpoint_rows_found += len(window_index)
            yield from _process_window(window, window_index)
    if batch.checkpoints:
        yield batch
