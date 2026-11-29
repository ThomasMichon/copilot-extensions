"""Native absent-ID deletion controls in both supported store layouts."""

from __future__ import annotations

import numpy as np
import pytest
from test_content_delta_writes import store as store
from test_embedding_pair_reuse import chunk

from agent_index.index_config import IndexConfig
from agent_index.store.multi_model_store import MultiModelStore
from agent_index.store.source_layout import validate_source_store

pytestmark = [pytest.mark.portfolio_tier("T3"), pytest.mark.effect("filesystem")]


def test_absent_vector_deletes_preserve_unrelated_model_versions(
    store: tuple[IndexConfig, MultiModelStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _config, db = store
    removed, retained = chunk(), chunk(path="retained.md")
    db.upsert("a", [removed], np.ones((1, 2), np.float32))
    db.upsert("b", [retained], np.ones((1, 2), np.float32))
    unrelated = db.get_vector_table("b")._get_or_create_table()
    before = unrelated.to_arrow()
    version = unrelated.version
    assert db.reconcile_file_chunks(removed.source, removed.file_path, set()) == 1
    unrelated.checkout_latest()
    assert unrelated.version == version
    assert unrelated.to_arrow() == before
    assert db.get_vector_table("a").get_vectors([removed.chunk_id]) == {}

    vectors = db.get_vector_table("b")
    snapshot = db.projection_snapshot()
    vectors.delete_by_chunk_ids([removed.chunk_id])
    unrelated.checkout_latest()
    assert unrelated.version == version
    assert db.projection_snapshot() == snapshot

    def unavailable(*args: object, **kwargs: object) -> None:
        raise RuntimeError("vector presence unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(unrelated, "count_rows", unavailable)
        with pytest.raises(RuntimeError, match="vector presence unavailable"):
            vectors.delete_by_chunk_ids([retained.chunk_id])
    unrelated.checkout_latest()
    assert unrelated.version == version
    assert unrelated.to_arrow() == before
    if db._source_domain is not None:
        validate_source_store(db)
    vectors.delete_by_chunk_ids([removed.chunk_id, retained.chunk_id])
    assert vectors.get_vectors([removed.chunk_id, retained.chunk_id]) == {}
