"""Bounded single-scan streaming centroid pooling with disk spill fallback.

Pools per-item L2-normalized float32 centroids from a LanceDB vector table in
one chunk-ID count pass (no vectors decoded) plus exactly one vector scan:

* Single-chunk items in this model table compute their centroid immediately
  with zero buffering (including mixed-model items that have only 1 chunk in
  this model).
* Multi-chunk items buffer in RAM up to ``max_pending_vectors`` and flush via
  :func:`pool_vectors` in canonical ``(line_start, line_end)`` order as soon as
  all of their model-local chunks are observed.
* Scattered items that would exceed ``max_pending_vectors`` and oversized items
  whose own chunk count exceeds ``max_pending_vectors`` spill raw float32 bytes
  into one unlinked :func:`tempfile.TemporaryFile` during the same scan, then
  reduce in canonical line order in chunks of at most ``max_pending_vectors``
  vectors so peak RAM never exceeds the bound and the vector table is never
  rescanned.
"""

from __future__ import annotations

import tempfile
from contextlib import ExitStack
from typing import IO, Any

import numpy as np
import pyarrow as pa  # type: ignore[import-not-found]

from .item_repr import pool_vectors

#: Default hard cap on multi-chunk vectors retained in RAM during pooling.
MAX_PENDING_VECTORS = 4096


def count_model_item_chunks(
    table: Any,
    total: int,
    chunk_to_item: dict[str, tuple[int, int, float]],
    *,
    strict: bool,
) -> dict[int, int]:
    """Count distinct chunks per item present in *table* without reading vectors."""
    counts: dict[int, int] = {}
    seen_cids: set[str] = set()
    scanned = 0
    query = table.search().select(["chunk_id"]).limit(total)
    to_batches = getattr(query, "to_batches", None)
    if callable(to_batches):
        for batch in to_batches():
            scanned += batch.num_rows
            for cid in batch.column("chunk_id").to_pylist():
                if isinstance(cid, str) and cid not in seen_cids:
                    hit = chunk_to_item.get(cid)
                    if hit is not None:
                        seen_cids.add(cid)
                        counts[hit[0]] = counts.get(hit[0], 0) + 1
    else:
        rows = query.to_list()
        scanned = len(rows)
        for row in rows:
            cid = row.get("chunk_id")
            if isinstance(cid, str) and cid not in seen_cids:
                hit = chunk_to_item.get(cid)
                if hit is not None:
                    seen_cids.add(cid)
                    counts[hit[0]] = counts.get(hit[0], 0) + 1
    if strict and scanned != total:
        raise RuntimeError("Incomplete vector table scan")
    return counts


class _BoundedPooler:
    """Single-scan accumulator enforcing a strict ``max_pending_vectors`` cap."""

    def __init__(
        self,
        *,
        dim: int,
        model_counts: dict[int, int],
        max_pending_vectors: int,
        stack: ExitStack,
    ) -> None:
        self._dim = dim
        self._vec_bytes = dim * 4
        self._model_counts = model_counts
        self._cap = max_pending_vectors
        self._stack = stack
        self._pending: dict[int, dict[int, tuple[float, np.ndarray[Any, Any]]]] = {}
        self._spilled: dict[int, dict[int, tuple[float, int]]] = {}
        self._spill_fh: IO[bytes] | None = None
        self._buffered = 0
        self.peak_buffered = 0
        self.out: dict[int, np.ndarray[Any, Any]] = {}

    def _note_peak(self, count: int) -> None:
        if count > self.peak_buffered:
            self.peak_buffered = count

    def _ensure_spill_file(self) -> IO[bytes]:
        if self._spill_fh is None:
            self._spill_fh = self._stack.enter_context(tempfile.TemporaryFile())
        return self._spill_fh

    def _write_spill(self, vec: np.ndarray[Any, Any]) -> int:
        fh = self._ensure_spill_file()
        offset = fh.tell()
        fh.write(np.ascontiguousarray(vec, dtype=np.float32).tobytes())
        return offset

    def _spill_item(self, item_idx: int) -> dict[int, tuple[float, int]]:
        disk_slots = self._spilled.get(item_idx)
        if disk_slots is None:
            disk_slots = {}
            self._spilled[item_idx] = disk_slots
        ram_slots = self._pending.pop(item_idx, None)
        if ram_slots:
            self._buffered -= len(ram_slots)
            for pos, (weight, vec) in ram_slots.items():
                disk_slots[pos] = (weight, self._write_spill(vec))
        return disk_slots

    def record(self, hit: tuple[int, int, float], vec: np.ndarray[Any, Any]) -> None:
        item_idx, pos, weight = hit
        expected = self._model_counts.get(item_idx, 1)
        if expected <= 1:
            self.out[item_idx] = pool_vectors(
                vec.reshape(1, -1), np.asarray([weight], dtype=np.float32),
            )
            return

        if item_idx in self._spilled or expected > self._cap:
            disk_slots = self._spill_item(item_idx)
            disk_slots[pos] = (weight, self._write_spill(vec))
            return

        slots = self._pending.get(item_idx)
        if slots is None:
            if self._buffered >= self._cap:
                disk_slots = self._spill_item(item_idx)
                disk_slots[pos] = (weight, self._write_spill(vec))
                return
            slots = {}
            self._pending[item_idx] = slots

        if pos not in slots:
            if self._buffered >= self._cap:
                disk_slots = self._spill_item(item_idx)
                disk_slots[pos] = (weight, self._write_spill(vec))
                return
            self._buffered += 1
            self._note_peak(self._buffered)

        slots[pos] = (weight, vec.copy())
        if len(slots) == expected:
            self._buffered -= len(slots)
            del self._pending[item_idx]
            ordered = [slots[p] for p in sorted(slots)]
            self.out[item_idx] = pool_vectors(
                np.vstack([v for _w, v in ordered]),
                np.asarray([w for w, _v in ordered], dtype=np.float32),
            )

    def finish(self) -> dict[int, np.ndarray[Any, Any]]:
        for item_idx in list(self._pending):
            slots = self._pending.pop(item_idx)
            self._buffered -= len(slots)
            ordered = [slots[p] for p in sorted(slots)]
            self.out[item_idx] = pool_vectors(
                np.vstack([v for _w, v in ordered]),
                np.asarray([w for w, _v in ordered], dtype=np.float32),
            )

        if self._spilled and self._spill_fh is not None:
            fh = self._spill_fh
            for item_idx, disk_slots in self._spilled.items():
                ordered_disk = [disk_slots[p] for p in sorted(disk_slots)]
                self.out[item_idx] = self._pool_spilled_item(fh, ordered_disk)
            self._spilled.clear()
        return self.out

    def _read_chunk(
        self, fh: IO[bytes], slice_entries: list[tuple[float, int]],
    ) -> tuple[np.ndarray[Any, Any], np.ndarray[Any, Any]]:
        count = len(slice_entries)
        self._note_peak(count)
        mat = np.empty((count, self._dim), dtype=np.float32)
        weights = np.empty(count, dtype=np.float32)
        for i, (w, offset) in enumerate(slice_entries):
            fh.seek(offset)
            raw = fh.read(self._vec_bytes)
            if len(raw) != self._vec_bytes:
                raise RuntimeError("Truncated centroid spill record")
            mat[i] = np.frombuffer(raw, dtype=np.float32)
            weights[i] = w
        return mat, weights

    def _pool_spilled_item(
        self, fh: IO[bytes], ordered: list[tuple[float, int]],
    ) -> np.ndarray[Any, Any]:
        if len(ordered) <= self._cap:
            mat, weights = self._read_chunk(fh, ordered)
            return pool_vectors(mat, weights)

        # Oversized item (> max_pending_vectors): reduce row-by-row in canonical
        # line order across fixed slices <= cap so float32 accumulation order
        # matches NumPy's sequential axis=0 reduction in pool_vectors() while
        # peak RAM never exceeds max_pending_vectors.
        raw_weights = np.clip(
            np.asarray([w for w, _off in ordered], dtype=np.float32), 0.0, None,
        )
        use_uniform = not bool(np.any(raw_weights > 0))
        w_total = (
            np.ones(len(ordered), dtype=np.float32).sum()
            if use_uniform
            else raw_weights.sum()
        )
        vec_sum = np.zeros(self._dim, dtype=np.float32)
        for start in range(0, len(ordered), self._cap):
            end = min(start + self._cap, len(ordered))
            mat, chunk_w = self._read_chunk(fh, ordered[start:end])
            if use_uniform:
                chunk_w = np.ones(end - start, dtype=np.float32)
            else:
                chunk_w = np.clip(chunk_w, 0.0, None)
            weighted = mat * chunk_w[:, None]
            for i in range(end - start):
                vec_sum += weighted[i]
        centroid: np.ndarray[Any, Any] = (vec_sum / w_total).astype(np.float32)
        norm = float(np.linalg.norm(centroid))
        if norm > 0:
            centroid = (centroid / norm).astype(np.float32, copy=False)
        return centroid


def stream_pool_item_centroids(
    table: Any,
    dim: int,
    chunk_to_item: dict[str, tuple[int, int, float]],
    *,
    strict: bool = False,
    max_pending_vectors: int = MAX_PENDING_VECTORS,
    peak_observer: list[int] | None = None,
) -> dict[int, np.ndarray[Any, Any]]:
    """Run the count pass + single bounded vector scan over *table*."""
    if not chunk_to_item:
        return {}
    if max_pending_vectors <= 0:
        raise ValueError("max_pending_vectors must be positive")
    total = int(table.count_rows())
    if total == 0:
        return {}
    model_counts = count_model_item_chunks(
        table, total, chunk_to_item, strict=strict,
    )
    if not model_counts:
        return {}

    with ExitStack() as stack:
        pooler = _BoundedPooler(
            dim=dim,
            model_counts=model_counts,
            max_pending_vectors=max_pending_vectors,
            stack=stack,
        )
        scanned = 0
        query = table.search().select(["chunk_id", "vector"]).limit(total)
        to_batches = getattr(query, "to_batches", None)
        if callable(to_batches):
            for batch in to_batches():
                n = batch.num_rows
                scanned += n
                if n == 0:
                    continue
                cids = batch.column("chunk_id").to_pylist()
                vec_col = batch.column("vector")
                if strict and vec_col.null_count > 0:
                    raise RuntimeError("Stored vector is missing")
                # Fast path: FixedSizeListArray of matching dim with no nulls.
                # flatten() honors non-zero Arrow slice offsets.
                if (
                    vec_col.null_count == 0
                    and pa.types.is_fixed_size_list(vec_col.type)
                    and vec_col.type.list_size == dim
                ):
                    flat = vec_col.flatten().to_numpy(zero_copy_only=False)
                    mat = np.asarray(flat, dtype=np.float32).reshape(n, dim)
                    if strict and not np.isfinite(mat).all():
                        raise RuntimeError(
                            "Stored vector has invalid dimensions or values"
                        )
                    for row_i, cid in enumerate(cids):
                        hit = chunk_to_item.get(cid)
                        if hit is not None:
                            pooler.record(hit, mat[row_i])
                else:
                    _record_py_vectors(
                        cids, vec_col.to_pylist(), chunk_to_item, dim,
                        pooler, strict=strict,
                    )
        else:
            rows = query.to_list()
            scanned = len(rows)
            _record_py_vectors(
                [r.get("chunk_id") for r in rows],
                [r.get("vector") for r in rows],
                chunk_to_item,
                dim,
                pooler,
                strict=strict,
            )
        if strict and scanned != total:
            raise RuntimeError("Incomplete vector table scan")
        out = pooler.finish()
        if peak_observer is not None:
            peak_observer.append(pooler.peak_buffered)
        return out


def _record_py_vectors(
    cids: list[Any],
    vecs: list[Any],
    chunk_to_item: dict[str, tuple[int, int, float]],
    dim: int,
    pooler: _BoundedPooler,
    *,
    strict: bool,
) -> None:
    for cid, vec in zip(cids, vecs, strict=True):
        if vec is None:
            if strict:
                raise RuntimeError("Stored vector is missing")
            continue
        arr = np.asarray(vec, dtype=np.float32)
        if strict and (arr.shape != (dim,) or not np.isfinite(arr).all()):
            raise RuntimeError("Stored vector has invalid dimensions or values")
        if arr.shape != (dim,):
            continue
        hit = chunk_to_item.get(cid)
        if hit is not None:
            pooler.record(hit, arr)
