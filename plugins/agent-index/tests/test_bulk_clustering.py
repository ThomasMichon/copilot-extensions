"""Regression tests for bulk item-representation scans and tiled clustering."""

from __future__ import annotations

from pathlib import Path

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
