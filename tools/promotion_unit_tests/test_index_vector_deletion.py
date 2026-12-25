"""Absent-ID cleanup must not publish a vector mutation."""

from __future__ import annotations

import importlib.util
import sys
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

SOURCE = Path(__file__).resolve().parents[2] / "plugins/agent-index/src/agent_index/store"


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    package = "_promotion_vector_deletion"
    parent = ModuleType(package)
    parent.__path__ = []
    monkeypatch.setitem(sys.modules, package, parent)
    for name in ("numpy", "pyarrow"):
        monkeypatch.setitem(sys.modules, name, ModuleType(name))
    for name, fields in (
        ("source_layout", {
            "PointScope": object, "SourceDomain": object, "SourceLayoutError": ValueError,
            "source_read": lambda fn: fn, "source_write": lambda fn: fn,
        }),
        ("repo_filter", {"_sql_str": lambda value: value.replace("'", "''")}),
        ("bucket_projection", {"MAX_BUCKETS": 10, "mutation_buckets": lambda values: set(values)}),
    ):
        module = ModuleType(f"{package}.{name}")
        for field, value in fields.items():
            setattr(module, field, value)
        monkeypatch.setitem(sys.modules, module.__name__, module)
    loaded = []
    for name in ("vector_table", "source_projection"):
        spec = importlib.util.spec_from_file_location(f"{package}.{name}", SOURCE / f"{name}.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
        loaded.append(module)
    return SimpleNamespace(vectors=loaded[0], projection=loaded[1])


@pytest.mark.parametrize("present", [False, True])
def test_direct_vector_delete_requires_matching_rows(api: SimpleNamespace, present: bool) -> None:
    events: list[tuple[str, Any]] = []

    def count_rows(predicate: str) -> int:
        events.append(("lookup", predicate))
        return int(present)

    table = SimpleNamespace(
        count_rows=count_rows,
        delete=lambda predicate: events.append(("delete", predicate)),
    )
    vectors = object.__new__(api.vectors.VectorTable)
    vectors._table = table
    vectors._get_or_create_table = lambda: table
    vectors._table_name = "vectors_code"
    vectors._source_domain = SimpleNamespace(
        effect=lambda operation: events.append(("effect", operation)),
    )
    vectors.delete_by_chunk_ids(["removed", "missing"])
    predicate = "chunk_id IN ('removed', 'missing')"
    assert events == [
        ("lookup", predicate),
        *([("effect", "vector-delete:vectors_code"), ("delete", predicate)] if present else []),
    ]


def test_direct_presence_failure_cannot_authorize_delete(api: SimpleNamespace) -> None:
    def unavailable(_predicate: str) -> int:
        raise RuntimeError("presence unavailable")

    vectors = object.__new__(api.vectors.VectorTable)
    vectors._table = object()
    vectors._table_name = "vectors_code"
    vectors._get_or_create_table = lambda: SimpleNamespace(
        count_rows=unavailable,
        delete=lambda _predicate: pytest.fail("delete after failed lookup"),
    )
    vectors._source_domain = SimpleNamespace(
        effect=lambda _operation: pytest.fail("effect before successful lookup"),
    )
    with pytest.raises(RuntimeError, match="presence unavailable"):
        vectors.delete_by_chunk_ids(["removed"])


@pytest.mark.parametrize("present", [False, True])
def test_uncached_delete_observes_complete_table_catalog_without_creating(
    api: SimpleNamespace, present: bool,
) -> None:
    pages: list[str | None] = []
    effects: list[str] = []

    def list_tables(*, page_token: str | None) -> SimpleNamespace:
        pages.append(page_token)
        if page_token is None:
            return SimpleNamespace(tables=["another_model"], page_token="next")
        assert page_token == "next"
        return SimpleNamespace(tables=["vectors_code"] if present else [], page_token=None)

    vectors = object.__new__(api.vectors.VectorTable)
    vectors._table = None
    vectors._table_name = "vectors_code"
    vectors._db = SimpleNamespace(list_tables=list_tables)
    vectors._source_domain = SimpleNamespace(effect=lambda operation: effects.append(operation))

    def existing_table() -> SimpleNamespace:
        assert present
        return SimpleNamespace(
            count_rows=lambda _predicate: 1,
            delete=lambda _predicate: effects.append("delete"),
        )

    vectors._get_or_create_table = existing_table
    vectors.delete_by_chunk_ids(["removed"])
    assert pages == [None, "next"]
    assert effects == (["vector-delete:vectors_code", "delete"] if present else [])


def test_catalog_failure_cannot_create_or_mutate_a_model(api: SimpleNamespace) -> None:
    def unavailable(**kwargs: object) -> None:
        raise RuntimeError("catalog unavailable")

    vectors = object.__new__(api.vectors.VectorTable)
    vectors._table = None
    vectors._table_name = "vectors_code"
    vectors._db = SimpleNamespace(list_tables=unavailable)
    vectors._get_or_create_table = lambda: pytest.fail("creation after failed catalog")
    with pytest.raises(RuntimeError, match="catalog unavailable"):
        vectors.delete_by_chunk_ids(["removed"])


@pytest.mark.parametrize("present", [False, True])
def test_canonical_cleanup_checks_models_before_bucket_effects(
    api: SimpleNamespace, present: bool,
) -> None:
    events: list[tuple[str, Any]] = []

    @contextmanager
    def mutation(name: str, operation: str, sources: Any) -> Any:
        events.append(("effect", operation))
        yield

    batch = SimpleNamespace(
        column=lambda name: SimpleNamespace(
            to_pylist=lambda: ["removed"] if name == "chunk_id" else ["sample:code"],
        ),
    )
    reader = iter([batch])

    class Reader:
        def __iter__(self) -> Any:
            return reader

        def close(self) -> None:
            events.append(("reader", "closed"))

    query = SimpleNamespace()
    query.where = lambda *args, **kwargs: query
    query.select = lambda *args: query
    query.limit = lambda *args: query
    query.to_batches = lambda **kwargs: Reader()
    content_table = SimpleNamespace(
        search=lambda: query,
        delete=lambda predicate: events.append(("content-delete", predicate)),
    )

    def count_rows(predicate: str) -> int:
        events.append(("lookup", predicate))
        return int(present)

    vector_table = SimpleNamespace(
        name="vectors_code",
        schema=SimpleNamespace(names=["vector"]),
        count_rows=count_rows,
        delete=lambda predicate: events.append(("vector-delete", predicate)),
    )
    content = SimpleNamespace(
        _get_or_create_table=lambda: content_table,
        _source_domain=SimpleNamespace(bucket_mutation=mutation),
        _table_name="chunks",
        _db=SimpleNamespace(
            list_tables=lambda: SimpleNamespace(tables=["vectors_code"]),
            open_table=lambda _name: vector_table,
        ),
    )
    assert api.projection.delete_canonical(content, "selected file", return_ids=True) == ["removed"]
    assert events == [
        ("lookup", "chunk_id IN ('removed')"),
        *([
            ("effect", "vector-delete:vectors_code"),
            ("vector-delete", "chunk_id IN ('removed')"),
        ] if present else []),
        ("reader", "closed"),
        ("effect", "canonical-delete:chunks"),
        ("content-delete", "selected file"),
    ]
