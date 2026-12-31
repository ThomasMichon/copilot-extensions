"""Similarity clustering — group item centroids into near-duplicate clusters.

A clustering run operates on a single ``(bucket, model_id)`` slice: items that
share a source bucket (e.g. all ``forge:issues`` across repos) and live in the
same embedding space.  Items become nodes; an edge joins two items whose
centroid cosine meets the slice's threshold *or* whose content is byte-identical
(same exact-dup key).  Connected components of size >= ``min_size`` are clusters.

This module is pure and store-free — it takes centroids and returns ``Cluster``
objects — so the algorithm is unit-testable without LanceDB or SQLite.  The
data-access sweep that feeds it lives in ``agent_index.indexing.cluster_pass``.

Cost note: edges are found from the per-slice cosine matrix (``M @ M.T``), which
is O(n^2) in the slice size.  An *item* count is far smaller than the chunk
count agent-index is sized for (~25K chunks), and clustering is an offline post-index
pass, so this is tractable today; swapping edge discovery for per-item ANN
top-k is the future optimization if a single bucket ever grows large.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any

import numpy as np


@dataclass(frozen=True)
class ClusterEntry:
    """One item's input to clustering, within a single embedding space."""

    source: str
    file_path: str
    centroid: np.ndarray[Any, Any]  # L2-normalized item centroid for this model
    content_hash: str  # item-level exact-dup key


@dataclass(frozen=True)
class ClusterMember:
    """A clustered item plus its relation to the cluster representative."""

    source: str
    file_path: str
    score: float  # cosine to the representative (the rep itself is 1.0)
    is_exact_dupe: bool  # shares its content hash with another member


@dataclass(frozen=True)
class Cluster:
    """A group of similar items within one ``(bucket, model_id)`` slice."""

    bucket: str
    model_id: str
    members: tuple[ClusterMember, ...]  # representative first, then by score
    has_exact_dupes: bool

    @property
    def representative(self) -> ClusterMember:
        return self.members[0]

    @property
    def size(self) -> int:
        return len(self.members)

    @property
    def avg_score(self) -> float:
        """Mean member-to-representative cosine (excluding the rep itself)."""
        if len(self.members) <= 1:
            return 1.0
        return float(
            sum(m.score for m in self.members[1:]) / (len(self.members) - 1)
        )


def source_bucket(source: str) -> str:
    """Collapse a source string to its clustering bucket.

    Takes the first two colon segments, so:
      ``forge:issues:owner/repo`` -> ``forge:issues`` (issues cluster across
      repos), ``service-feed:clips`` -> ``service-feed:clips``,
      ``analysis-feed:videos`` -> ``analysis-feed:videos``.
    """
    if not source:
        return source
    return ":".join(source.split(":")[:2])


def validate_bucket(bucket: str) -> None:
    if (not isinstance(bucket, str) or not bucket or len(bucket.encode()) > 256
            or any(ord(char) < 32 for char in bucket) or source_bucket(bucket) != bucket):
        raise ValueError("Invalid clustering bucket")


class _UnionFind:
    def __init__(self, n: int) -> None:
        self._parent = list(range(n))

    def find(self, x: int) -> int:
        root = x
        while self._parent[root] != root:
            root = self._parent[root]
        # Path compression.
        while self._parent[x] != root:
            self._parent[x], x = root, self._parent[x]
        return root

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self._parent[rb] = ra


#: Row-block size for tiled cosine edge discovery and large-component medoids.
#: Bounds peak scratch memory to O(block_size * n) (~tens of MiB even at tens
#: of thousands of items) instead of materializing an n x n float32 matrix plus
#: int64 upper-triangle index arrays.
_SIMILARITY_BLOCK_SIZE = 512


def _component_medoid(
    sub_matrix: np.ndarray[Any, Any],
    *,
    block_size: int = _SIMILARITY_BLOCK_SIZE,
) -> tuple[int, np.ndarray[Any, Any]]:
    """Return ``(rep_local_index, cosine_scores_to_rep)`` for one component."""
    m = sub_matrix.shape[0]
    lo = np.float32(-1.0)
    hi = np.float32(1.0)
    if m <= block_size:
        sub = np.clip(sub_matrix @ sub_matrix.T, lo, hi)
        rep_local = int(np.argmax(sub.sum(axis=1)))
        return rep_local, sub[:, rep_local]
    row_sums = np.empty(m, dtype=np.float32)
    for start in range(0, m, block_size):
        end = min(start + block_size, m)
        tile = np.clip(sub_matrix[start:end] @ sub_matrix.T, lo, hi)
        row_sums[start:end] = tile.sum(axis=1)
    rep_local = int(np.argmax(row_sums))
    rep_scores = np.clip(sub_matrix @ sub_matrix[rep_local], lo, hi)
    return rep_local, rep_scores


def build_clusters(
    entries: list[ClusterEntry],
    *,
    bucket: str,
    model_id: str,
    threshold: float,
    min_size: int = 2,
    block_size: int = _SIMILARITY_BLOCK_SIZE,
) -> list[Cluster]:
    """Cluster one ``(bucket, model_id)`` slice into near-duplicate groups.

    Args:
        entries: Items in this slice (all centroids same dim, L2-normalized).
        bucket / model_id: Slice identity, stamped onto each ``Cluster``.
        threshold: Minimum centroid cosine for a similarity edge.
        min_size: Smallest component reported as a cluster (default 2).
        block_size: Row-tile size for upper-triangle similarity scans.

    Returns:
        Clusters sorted largest/tightest first; the representative (cluster
        medoid) is always ``members[0]``.
    """
    n = len(entries)
    if n < min_size:
        return []
    if block_size <= 0:
        raise ValueError("block_size must be positive")

    matrix = np.vstack([e.centroid for e in entries]).astype(np.float32, copy=False)
    uf = _UnionFind(n)

    # Blocked upper-triangle similarity edges: computes (B x (n - start)) tiles
    # and scans one row at a time so dense duplicate-heavy buckets never
    # materialize all matching (row, col) edge coordinates for an entire tile.
    for start in range(0, n, block_size):
        end = min(start + block_size, n)
        width = end - start
        tile = matrix[start:end] @ matrix[start:].T
        np.clip(tile, -1.0, 1.0, out=tile)
        for r in range(width):
            cols = np.flatnonzero(tile[r, r + 1 :] >= threshold)
            if cols.size:
                a = start + r
                offset = start + r + 1
                for c in cols.tolist():
                    uf.union(a, offset + c)

    # Exact-duplicate edges: identical content always lands in one cluster,
    # even if a (mis)tuned threshold would otherwise separate it.
    hashes = [e.content_hash for e in entries]
    by_hash: dict[str, list[int]] = defaultdict(list)
    for i, h in enumerate(hashes):
        by_hash[h].append(i)
    for idxs in by_hash.values():
        for k in range(1, len(idxs)):
            uf.union(idxs[0], idxs[k])

    components: dict[int, list[int]] = defaultdict(list)
    for i in range(n):
        components[uf.find(i)].append(i)

    clusters: list[Cluster] = []
    for member_idxs in components.values():
        if len(member_idxs) < min_size:
            continue

        sub_matrix = matrix[member_idxs]
        rep_local, rep_scores = _component_medoid(sub_matrix, block_size=block_size)
        rep_global = member_idxs[rep_local]

        hash_counts = Counter(hashes[i] for i in member_idxs)
        members = [
            ClusterMember(
                source=entries[gi].source,
                file_path=entries[gi].file_path,
                score=float(rep_scores[local_i]),
                is_exact_dupe=hash_counts[hashes[gi]] > 1,
            )
            for local_i, gi in enumerate(member_idxs)
        ]
        # Representative first, then by descending score.
        members.sort(
            key=lambda m: (
                m.source == entries[rep_global].source
                and m.file_path == entries[rep_global].file_path,
                m.score,
            ),
            reverse=True,
        )
        has_exact = any(c > 1 for c in hash_counts.values())
        clusters.append(
            Cluster(
                bucket=bucket,
                model_id=model_id,
                members=tuple(members),
                has_exact_dupes=has_exact,
            )
        )

    clusters.sort(key=lambda c: (c.size, c.avg_score), reverse=True)
    return clusters
