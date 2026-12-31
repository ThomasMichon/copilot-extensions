"""Regression tests for bulk item-representation scans and tiled clustering."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pytest

from agent_index.chunking.base import Chunk
from agent_index.index_config import IndexConfig, ModelProfile
from agent_index.store.clustering import ClusterEntry, build_clusters
from agent_index.store.multi_model_store import MultiModelStore
from agent_index.store.source_layout import LAYOUT, initialize_source_store


def _forbidden(*_args: object, **_kwargs: object) -> None:
    raise AssertionError("bulk clustering path must not issue N+1 per-item queries")


@pytest.mark.parametrize("selected", [False, True], ids=["legacy", "source-aware"])
def test_iter_item_representations_uses_bulk_scan_without_n_plus_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    selected: bool,
) -> None:
    if selected:
        monkeypatch.setenv("AGENT_INDEX_STORE_LAYOUT", LAYOUT)
    else:
        monkeypatch.delenv("AGENT_INDEX_STORE_LAYOUT", raising=False)
    config = IndexConfig(
        data_dir=tmp_path / "data",
        model_profiles={
            "small": ModelProfile("small", "fixture-model", dim=2, table_name="vectors_small"),
            "extra": ModelProfile("extra", "fixture-extra", dim=2, table_name="vectors_extra"),
        },
        cluster_enabled=True,
    )
    config.ensure_dirs()
    if selected:
        store = initialize_source_store(config)
    else:
        store = MultiModelStore(config.lance_dir)
        for profile in config.model_profiles.values():
            store.register_model(profile)

    c0 = Chunk("single line", "one.md", "text", "markdown", 1, 1, "git:sample")
    c1 = Chunk("line 1", "multi.md", "text", "markdown", 1, 2, "git:sample")
    c2 = Chunk("lines 3-10", "multi.md", "text", "markdown", 3, 10, "git:sample")
    store.upsert(
        "small",
        [c0, c1, c2],
        np.array([[1.0, 0.0], [1.0, 0.0], [0.0, 1.0]], np.float32),
    )
    store.upsert_vectors("extra", [c2], np.array([[0.0, 1.0]], np.float32))

    expected = {
        (src, path): store.item_representation(src, path, strict=True)
        for src, path in store.content_store.distinct_items(strict=True)
    }

    monkeypatch.setattr(store.content_store, "distinct_items", _forbidden)
    monkeypatch.setattr(store.content_store, "get_chunks_for_file", _forbidden)
    for vt in store._vector_tables.values():
        monkeypatch.setattr(vt, "get_vectors", _forbidden)

    bulk = list(store.iter_item_representations(strict=True))
    assert [(r.source, r.file_path) for r in bulk] == sorted(expected)
    by_path = {r.file_path: r for r in bulk}
    assert set(by_path["one.md"].centroids) == {"small"}
    assert set(by_path["multi.md"].centroids) == {"small", "extra"}
    for rep in bulk:
        ref = expected[(rep.source, rep.file_path)]
        assert ref is not None
        assert rep.content_hash == ref.content_hash
        assert rep.chunk_count == ref.chunk_count
        assert set(rep.centroids) == set(ref.centroids)
        for model_id, vec in rep.centroids.items():
            assert np.allclose(vec, ref.centroids[model_id], atol=1e-6)


def test_build_clusters_blocked_matches_unblocked_across_tile_boundaries() -> None:
    rng = np.random.default_rng(42)
    entries: list[ClusterEntry] = []
    centers = [
        np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32),
        np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32),
        np.array([0.0, 0.0, 1.0, 0.0], dtype=np.float32),
    ]
    idx = 0
    for c_i, center in enumerate(centers):
        for m in range(7):
            v = center + rng.normal(0.0, 0.03, size=4).astype(np.float32)
            v = v / np.linalg.norm(v)
            entries.append(ClusterEntry("git:sample", f"c{c_i}_{m}.md", v, f"h_{idx}"))
            idx += 1
    entries.append(
        ClusterEntry("git:sample", "dup_a.md", np.array([0, 0, 0, 1], np.float32), "dup_hash")
    )
    entries.append(
        ClusterEntry("git:sample", "dup_b.md", np.array([0, 0, 0, -1], np.float32), "dup_hash")
    )

    unblocked = build_clusters(
        entries, bucket="git:sample", model_id="small", threshold=0.9, block_size=100,
    )
    blocked = build_clusters(
        entries, bucket="git:sample", model_id="small", threshold=0.9, block_size=3,
    )
    assert len(blocked) == len(unblocked) == 4
    for b_cl, u_cl in zip(blocked, unblocked, strict=True):
        assert b_cl.size == u_cl.size
        assert b_cl.has_exact_dupes == u_cl.has_exact_dupes
        assert [(m.source, m.file_path, m.is_exact_dupe) for m in b_cl.members] == [
            (m.source, m.file_path, m.is_exact_dupe) for m in u_cl.members
        ]
        for bm, um in zip(b_cl.members, u_cl.members, strict=True):
            assert np.isclose(bm.score, um.score, atol=1e-6)


def test_build_clusters_medoid_near_tie_matches_across_block_sizes() -> None:
    """Tiled medoid reduction preserves float32 precision so block_size cannot flip ties."""
    entries: list[ClusterEntry] = [
        ClusterEntry(
            "git:sample", f"item_{i:04d}.md",
            np.array([1.0, 0.0], dtype=np.float32), "same_hash",
        )
        for i in range(512)
    ]
    v_nudge = np.array([1.0, 1e-8], dtype=np.float32)
    v_nudge = v_nudge / np.linalg.norm(v_nudge)
    entries.append(ClusterEntry("git:sample", "item_0512.md", v_nudge, "same_hash"))
    entries.append(
        ClusterEntry(
            "git:sample", "item_0513.md",
            np.array([0.0, 1.0], dtype=np.float32), "same_hash",
        )
    )

    dense = build_clusters(
        entries, bucket="git:sample", model_id="small", threshold=0.95, block_size=1024,
    )
    tiled = build_clusters(
        entries, bucket="git:sample", model_id="small", threshold=0.95, block_size=64,
    )
    assert len(dense) == len(tiled) == 1
    assert tiled[0].members[0].file_path == dense[0].members[0].file_path
    assert tiled[0].members[0].file_path == "item_0000.md"


def test_iter_item_representations_preserves_canonical_line_order_pooling(
    tmp_path: Path,
) -> None:
    """Out-of-order inserts and unchanged-chunk re-upserts match _item_from_records."""
    config = IndexConfig(
        data_dir=tmp_path / "data",
        model_profiles={
            "small": ModelProfile("small", "fixture-model", dim=2, table_name="vectors_small"),
        },
        cluster_enabled=True,
    )
    config.ensure_dirs()
    store = MultiModelStore(config.lance_dir)
    for profile in config.model_profiles.values():
        store.register_model(profile)

    # Equal-weight vectors whose float32 sum is order-sensitive:
    # ([1,0] + [-1,0]) + [1e-8,1] + [0,-1] -> [1e-8, 0] -> normalized [1, 0],
    # whereas scanning [-1,0] last cancels [1e-8, 0] in float32 -> zero vector.
    c1 = Chunk("l1", "order.md", "text", "markdown", 1, 1, "git:sample")
    c2 = Chunk("l2", "order.md", "text", "markdown", 2, 2, "git:sample")
    c3 = Chunk("l3", "order.md", "text", "markdown", 3, 3, "git:sample")
    c4 = Chunk("l4", "order.md", "text", "markdown", 4, 4, "git:sample")
    v1 = np.array([1.0, 0.0], dtype=np.float32)
    v2 = np.array([-1.0, 0.0], dtype=np.float32)
    v3 = np.array([1e-8, 1.0], dtype=np.float32)
    v4 = np.array([0.0, -1.0], dtype=np.float32)

    # Case 1: out-of-order insertion (c2 inserted last in table-scan order).
    store.upsert("small", [c1, c3, c4, c2], np.vstack([v1, v3, v4, v2]))
    ref = store.item_representation("git:sample", "order.md", strict=True)
    bulk = list(store.iter_item_representations(strict=True))
    assert ref is not None and len(bulk) == 1
    assert np.array_equal(bulk[0].centroids["small"], ref.centroids["small"])
    assert np.allclose(bulk[0].centroids["small"], np.array([1.0, 0.0], dtype=np.float32))

    # Case 2: unchanged-chunk re-upsert moving c2 to the tail of the vector table.
    store.upsert_vectors("small", [c2], np.vstack([v2]))
    ref2 = store.item_representation("git:sample", "order.md", strict=True)
    bulk2 = list(store.iter_item_representations(strict=True))
    assert ref2 is not None and len(bulk2) == 1
    assert np.array_equal(bulk2[0].centroids["small"], ref2.centroids["small"])
    assert np.allclose(bulk2[0].centroids["small"], np.array([1.0, 0.0], dtype=np.float32))


def test_pool_item_centroids_bounds_pending_buffer_for_mixed_and_scattered_items(
    tmp_path: Path,
) -> None:
    """Mixed-model items flush at their model-local count and scattered items respect the cap."""
    config = IndexConfig(
        data_dir=tmp_path / "data",
        model_profiles={
            "code": ModelProfile("code", "fixture-code", dim=2, table_name="vectors_code"),
            "prose": ModelProfile("prose", "fixture-prose", dim=2, table_name="vectors_prose"),
        },
        cluster_enabled=True,
    )
    config.ensure_dirs()
    store = MultiModelStore(config.lance_dir)
    for profile in config.model_profiles.values():
        store.register_model(profile)

    # 10 mixed-model items: each has 3 content chunks, only 1 embedded in `code`
    # and 2 embedded in `prose`. In `code`, every item has model-local count 1
    # so pending peak MUST be 0; in `prose` with interleaved order and cap=4,
    # peak buffered vectors MUST stay <= 4 while preserving exact centroids.
    code_chunks: list[Chunk] = []
    code_vecs: list[np.ndarray[Any, Any]] = []
    prose_first: list[Chunk] = []
    prose_second: list[Chunk] = []
    prose_first_vecs: list[np.ndarray[Any, Any]] = []
    prose_second_vecs: list[np.ndarray[Any, Any]] = []
    for i in range(10):
        c_code = Chunk(f"code-{i}", f"doc_{i:02d}.md", "code", "python", 1, 2, "git:mixed")
        c_p1 = Chunk(f"p1-{i}", f"doc_{i:02d}.md", "text", "markdown", 3, 4, "git:mixed")
        c_p2 = Chunk(f"p2-{i}", f"doc_{i:02d}.md", "text", "markdown", 5, 6, "git:mixed")
        code_chunks.append(c_code)
        code_vecs.append(np.array([1.0, float(i) * 0.1], dtype=np.float32))
        prose_first.append(c_p1)
        prose_first_vecs.append(np.array([1.0, 0.0], dtype=np.float32))
        prose_second.append(c_p2)
        prose_second_vecs.append(np.array([0.0, 1.0], dtype=np.float32))

    # Upsert all content chunks, then vectors in scattered order (all p1 before all p2).
    store.upsert("code", code_chunks, np.vstack(code_vecs))
    store.upsert(
        "prose",
        prose_first + prose_second,
        np.vstack(prose_first_vecs + prose_second_vecs),
    )

    grouped = store.content_store.all_item_chunk_meta(strict=True)
    keys = sorted(grouped)
    chunk_to_item: dict[str, tuple[int, int, float]] = {}
    for idx, key in enumerate(keys):
        for pos, (cid, _chash, lstart, lend) in enumerate(grouped[key]):
            chunk_to_item[cid] = (idx, pos, float(max(lend - lstart + 1, 1)))

    code_peak: list[int] = []
    code_pooled = store._vector_tables["code"].pool_item_centroids(
        chunk_to_item, strict=True, max_pending_vectors=4, _peak_observer=code_peak,
    )
    assert code_peak == [0]
    assert len(code_pooled) == 10

    prose_peak: list[int] = []
    prose_vt = store._vector_tables["prose"]
    real_table = prose_vt._get_or_create_table()
    search_calls = 0
    real_search = real_table.search

    def counted_search(*args: Any, **kwargs: Any) -> Any:
        nonlocal search_calls
        search_calls += 1
        return real_search(*args, **kwargs)

    real_table.search = counted_search
    prose_pooled = prose_vt.pool_item_centroids(
        chunk_to_item, strict=True, max_pending_vectors=4, _peak_observer=prose_peak,
    )
    # Strictly 1 chunk_id-only count scan + 1 vector scan (never quadratic!).
    assert search_calls == 2
    assert prose_peak[0] <= 4
    assert len(prose_pooled) == 10

    for idx, (src, fpath) in enumerate(keys):
        ref = store.item_representation(src, fpath, strict=True)
        assert ref is not None
        assert np.array_equal(code_pooled[idx], ref.centroids["code"])
        assert np.array_equal(prose_pooled[idx], ref.centroids["prose"])


def test_pool_item_centroids_enforces_hard_cap_on_oversized_single_item(
    tmp_path: Path,
) -> None:
    """A single item with more chunks than max_pending_vectors never exceeds the RAM cap."""
    config = IndexConfig(
        data_dir=tmp_path / "data",
        model_profiles={
            "small": ModelProfile("small", "fixture-model", dim=4, table_name="vectors_small"),
        },
        cluster_enabled=True,
    )
    config.ensure_dirs()
    store = MultiModelStore(config.lance_dir)
    for profile in config.model_profiles.values():
        store.register_model(profile)

    rng = np.random.default_rng(7)
    chunks = [
        Chunk(f"line-{i}", "giant.md", "text", "markdown", i * 5 + 1, i * 5 + 5, "git:big")
        for i in range(12)
    ]
    vecs = rng.normal(0.0, 1.0, size=(12, 4)).astype(np.float32)
    # Insert out of line order to also verify canonical line-order reduction.
    perm = [11, 0, 9, 2, 7, 4, 5, 6, 3, 8, 1, 10]
    store.upsert("small", [chunks[i] for i in perm], vecs[perm])

    grouped = store.content_store.all_item_chunk_meta(strict=True)
    keys = sorted(grouped)
    chunk_to_item: dict[str, tuple[int, int, float]] = {}
    for idx, key in enumerate(keys):
        for pos, (cid, _chash, lstart, lend) in enumerate(grouped[key]):
            chunk_to_item[cid] = (idx, pos, float(max(lend - lstart + 1, 1)))

    peak: list[int] = []
    pooled = store._vector_tables["small"].pool_item_centroids(
        chunk_to_item, strict=True, max_pending_vectors=3, _peak_observer=peak,
    )
    assert peak[0] <= 3
    ref = store.item_representation("git:big", "giant.md", strict=True)
    assert ref is not None
    assert np.array_equal(pooled[0], ref.centroids["small"])


def test_pool_item_centroids_oversized_spill_preserves_cancellation_order(
    tmp_path: Path,
) -> None:
    """Spill-slice boundaries do not alter float32 cancellation order vs pool_vectors."""
    config = IndexConfig(
        data_dir=tmp_path / "data",
        model_profiles={
            "small": ModelProfile("small", "fixture-model", dim=2, table_name="vectors_small"),
        },
        cluster_enabled=True,
    )
    config.ensure_dirs()
    store = MultiModelStore(config.lance_dir)
    for profile in config.model_profiles.values():
        store.register_model(profile)

    # With cap=4 and unit weights: [1,0], 3 zero rows, then [-1,0], [1e-8,1], [0,-1]
    # straddles the slice boundary at index 4. Sequential row summation yields [1,0];
    # summing slice 1 independently before adding slice 0 collapses to [0,0].
    vecs = np.array(
        [
            [1.0, 0.0],
            [0.0, 0.0],
            [0.0, 0.0],
            [0.0, 0.0],
            [-1.0, 0.0],
            [1e-8, 1.0],
            [0.0, -1.0],
        ],
        dtype=np.float32,
    )
    chunks = [
        Chunk(f"c-{i}", "cancel.md", "text", "markdown", i + 1, i + 1, "git:cancel")
        for i in range(len(vecs))
    ]
    store.upsert("small", list(reversed(chunks)), vecs[::-1])

    grouped = store.content_store.all_item_chunk_meta(strict=True)
    chunk_to_item = {
        cid: (0, pos, float(max(lend - lstart + 1, 1)))
        for pos, (cid, _chash, lstart, lend) in enumerate(grouped[("git:cancel", "cancel.md")])
    }
    peak: list[int] = []
    pooled = store._vector_tables["small"].pool_item_centroids(
        chunk_to_item, strict=True, max_pending_vectors=4, _peak_observer=peak,
    )
    assert peak[0] <= 4
    ref = store.item_representation("git:cancel", "cancel.md", strict=True)
    assert ref is not None
    assert np.array_equal(pooled[0], ref.centroids["small"])
    assert np.allclose(pooled[0], np.array([1.0, 0.0], dtype=np.float32))
