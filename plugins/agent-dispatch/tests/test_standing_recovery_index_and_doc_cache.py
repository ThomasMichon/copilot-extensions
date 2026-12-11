"""Regression tests for standing-recovery partial index and registrar document cache."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from agent_dispatch import registrar_discovery, registrar_doc_cache
from agent_dispatch.queue import TaskQueue
from agent_dispatch.registrar import RegistrarError


def test_standing_recovery_reconcile_query_uses_covering_partial_index(tmp_path: Path) -> None:
    queue = TaskQueue(tmp_path / "tasks.db")
    try:
        # Populate many finite tasks to resemble a real queue with historical rows.
        for i in range(50):
            queue.create(title=f"finite-{i}", prompt="x" * 200, repo="owner/repo")

        sql = (
            "SELECT id FROM tasks WHERE kind='standing-charter' AND id>? AND "
            "json_extract(standing_charter,'$.recovery') IS NOT NULL "
            "ORDER BY id LIMIT ?"
        )
        with queue._connect() as conn:
            plan_rows = conn.execute("EXPLAIN QUERY PLAN " + sql, ("", 50)).fetchall()
            plan_text = " ".join(str(row["detail"]) for row in plan_rows)
            assert "idx_tasks_standing_recovery_id" in plan_text
            assert "sqlite_autoindex_tasks_1" not in plan_text
            assert conn.execute(sql, ("", 50)).fetchall() == []
    finally:
        queue.close()


def test_registrar_doc_cache_hits_on_unchanged_file_and_invalidates_on_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registrar_doc_cache.clear()
    decl_path = tmp_path / "worker.yaml"
    decl_path.write_text(
        "name: demo-worker\nkind: supervised-lane\nrepos: owner/repo\nlabels:\n  - demo\n",
        encoding="utf-8",
    )

    decode_calls = 0
    orig_decode = registrar_discovery._decode

    def spy_decode(text: str, suffix: str, *, where: str) -> object:
        nonlocal decode_calls
        decode_calls += 1
        return orig_decode(text, suffix, where=where)

    monkeypatch.setattr(registrar_discovery, "_decode", spy_decode)

    # First read decodes once and populates the stat-validated cache.
    reads1: dict[Path, str | None] = {}
    decls1 = registrar_discovery.read_declaration_file_set(decl_path, document_reads=reads1)
    assert len(decls1) == 1
    assert decls1[0].name == "demo-worker"
    assert decode_calls == 1
    assert decl_path.resolve() in reads1 and isinstance(reads1[decl_path.resolve()], str)

    # Second read on unchanged file hits cache (0 decodes) while still recording document_reads.
    reads2: dict[Path, str | None] = {}
    decls2 = registrar_discovery.read_declaration_file_set(decl_path, document_reads=reads2)
    assert decls2 == decls1
    assert decode_calls == 1
    assert reads2 == reads1

    # Editing the file changes its stat identity and immediately re-decodes.
    decl_path.write_text(
        "name: demo-worker-v2\nkind: supervised-lane\nrepos: owner/repo\nlabels:\n  - demo\n  - extra\n",
        encoding="utf-8",
    )
    st = os.stat(decl_path)
    os.utime(decl_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    decls3 = registrar_discovery.read_declaration_file_set(decl_path)
    assert decls3[0].name == "demo-worker-v2"
    assert decode_calls == 2

    # Invalid YAML is never cached.
    bad_path = tmp_path / "broken.yaml"
    bad_path.write_text(":\n  - [\n", encoding="utf-8")
    with pytest.raises(RegistrarError):
        registrar_discovery.read_declaration_file_set(bad_path)
    assert decode_calls == 3
    with pytest.raises(RegistrarError):
        registrar_discovery.read_declaration_file_set(bad_path)
    assert decode_calls == 4
