"""Incremental lifecycle-log correctness and append-heavy work bounds."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, BinaryIO

import pytest

from agent_worktrees import jsonl_cache


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    jsonl_cache.clear()
    yield
    jsonl_cache.clear()


def _append(path: Path, raw: bytes) -> None:
    with path.open("ab") as handle:
        handle.write(raw)


def test_unchanged_snapshot_reuses_read_only_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "log.jsonl"
    path.write_bytes(b'{"event":"a"}\n')
    first = jsonl_cache.read_jsonl(path)
    monkeypatch.setattr(jsonl_cache, "_read_snapshot", lambda *args: pytest.fail("cache miss"))
    assert jsonl_cache.read_jsonl(path) is first


def test_append_work_is_linear_in_new_bytes_not_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "log.jsonl"
    line = b'{"event":"existing","nested":{"value":123}}\n'
    path.write_bytes(line * 100_000)
    original = jsonl_cache.read_jsonl(path)
    history = jsonl_cache._cache[(str(path), "strict")].complete
    reads = []
    parses = []
    read = jsonl_cache._read_snapshot
    loads = json.loads

    def counted_read(handle: BinaryIO, offset: int, size: int) -> bytes:
        reads.append(size - offset)
        return read(handle, offset, size)

    def counted_loads(raw: str) -> Any:
        parses.append(raw)
        return loads(raw)

    monkeypatch.setattr(jsonl_cache, "_read_snapshot", counted_read)
    monkeypatch.setattr(json, "loads", counted_loads)
    for i in range(20):
        _append(path, line)
        snapshot = jsonl_cache.read_jsonl(path)
        assert len(snapshot) == 100_001 + i
        assert isinstance(snapshot, jsonl_cache._Snapshot)
        assert jsonl_cache._cache[(str(path), "strict")].complete is history
        assert snapshot.records is history
        assert len(original) == 100_000
    assert reads == [len(line)] * 20
    assert len(parses) == 20


@pytest.mark.parametrize("initial", [b'{"event":"part', b'{"event":"valid"}'])
def test_unterminated_record_is_revisited_without_loss_or_duplicates(tmp_path: Path, initial: bytes) -> None:
    path = tmp_path / "log.jsonl"
    path.write_bytes(b'{"event":"first"}\n' + initial)
    first = jsonl_cache.read_jsonl(path)
    assert first[0]["event"] == "first"
    ending = b'ial"}\n' if initial.endswith(b"part") else b'\n'
    _append(path, ending + b'{"event":"last"}\n')
    assert [e["event"] for e in jsonl_cache.read_jsonl(path)] == [
        "first", "partial" if initial.endswith(b"part") else "valid", "last",
    ]
    assert first[0]["event"] == "first"


def test_partial_utf8_at_eof_completes_on_append(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    path.write_bytes(b'{"event":"\xe2')
    assert list(jsonl_cache.read_jsonl(path)) == []
    _append(path, b'\x82\xac"}\n')
    assert list(jsonl_cache.read_jsonl(path)) == [{"event": "\u20ac"}]


def test_same_stamp_atomic_replacement_invalidates_without_reader_signal(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    path.write_bytes(b'{"event":"old"}\n')
    assert list(jsonl_cache.read_jsonl(path)) == [{"event": "old"}]
    stamp = path.stat()
    replacement = tmp_path / "replacement.jsonl"
    replacement.write_bytes(b'{"event":"new"}\n')
    os.utime(replacement, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    replacement.replace(path)
    assert path.stat().st_size == stamp.st_size
    assert path.stat().st_mtime_ns == stamp.st_mtime_ns
    assert list(jsonl_cache.read_jsonl(path)) == [{"event": "new"}]


def test_delete_then_recreate_does_not_inherit_events(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    path.write_bytes(b'{"event":"old"}\n')
    jsonl_cache.read_jsonl(path)
    path.unlink()
    assert list(jsonl_cache.read_jsonl(path)) == []
    path.write_bytes(b'{"event":"new"}\n')
    assert list(jsonl_cache.read_jsonl(path)) == [{"event": "new"}]


@pytest.mark.parametrize("new", [b'{}\n', b'{"event":"new"}\n'])
def test_truncation_or_same_size_rewrite_resets_reader(tmp_path: Path, new: bytes) -> None:
    path = tmp_path / "log.jsonl"
    path.write_bytes(b'{"event":"old"}\n')
    jsonl_cache.read_jsonl(path)
    old = path.stat()
    path.write_bytes(new)
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns + 1_000_000))
    assert list(jsonl_cache.read_jsonl(path)) == [json.loads(new)]


def test_concurrent_append_cannot_extend_this_read_past_opening_size(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "log.jsonl"
    path.write_bytes(b'{"event":"first"}\n')
    read = jsonl_cache._read_snapshot
    calls = []

    def append_before_read(handle: BinaryIO, offset: int, size: int) -> bytes:
        calls.append(size)
        _append(path, b'{"event":"next"}\n')
        return read(handle, offset, size)

    monkeypatch.setattr(jsonl_cache, "_read_snapshot", append_before_read)
    assert list(jsonl_cache.read_jsonl(path)) == [{"event": "first"}]
    monkeypatch.setattr(jsonl_cache, "_read_snapshot", read)
    assert list(jsonl_cache.read_jsonl(path)) == [{"event": "first"}, {"event": "next"}]
    assert len(calls) == 1


def test_replacement_between_stat_and_open_uses_opened_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "log.jsonl"
    path.write_bytes(b'{"event":"first"}\n')
    jsonl_cache.read_jsonl(path)
    _append(path, b'{"event":"second"}\n')
    replacement = tmp_path / "replacement.jsonl"
    replacement.write_bytes(b'{"event":"replacement"}\n')
    original_open = Path.open
    replaced = False

    def racing_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        nonlocal replaced
        if self == path and not replaced:
            replaced = True
            replacement.replace(path)
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", racing_open)
    assert list(jsonl_cache.read_jsonl(path)) == [{"event": "replacement"}]


def test_decode_policy_isolated_and_malformed_lines_skipped(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    path.write_bytes(b'not json\n{"event":"ok","value":"a\xe2\x80\xa8b"}\n')
    assert list(jsonl_cache.read_jsonl(path)) == [{"event": "ok", "value": "a\u2028b"}]
    _append(path, b'{"event":"bad \xff"}\n')
    with pytest.raises(UnicodeDecodeError):
        jsonl_cache.read_jsonl(path)
    assert jsonl_cache.read_jsonl(path, errors="replace")[-1]["event"] == "bad \ufffd"


def test_cursors_are_bounded_and_explicitly_invalidated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jsonl_cache, "_MAX_FILES", 2)
    paths = [tmp_path / f"{i}.jsonl" for i in range(3)]
    for path in paths:
        path.write_bytes(b'{}\n')
        jsonl_cache.read_jsonl(path)
    assert len(jsonl_cache._cache) == 2
    assert (str(paths[0]), "strict") not in jsonl_cache._cache
    jsonl_cache.invalidate(paths[1])
    assert len(jsonl_cache._cache) == 1
    jsonl_cache.clear()
    assert not jsonl_cache._cache


def test_provisional_eof_view_does_not_copy_or_extend_prior_snapshot(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    path.write_bytes(b'{"event":"first"}\n{"event":"provisional"}')
    first = jsonl_cache.read_jsonl(path)
    storage = jsonl_cache._cache[(str(path), "strict")].complete
    assert isinstance(first, jsonl_cache._Snapshot)
    assert first.records is storage
    assert len(first.tail) == 1
    _append(path, b'\n{"event":"last"}\n')
    second = jsonl_cache.read_jsonl(path)
    assert isinstance(second, jsonl_cache._Snapshot)
    assert second.records is storage
    assert list(first) == [{"event": "first"}, {"event": "provisional"}]
    assert list(second) == [
        {"event": "first"}, {"event": "provisional"}, {"event": "last"},
    ]
    assert second[-1] == {"event": "last"}
    assert second[1:] == [{"event": "provisional"}, {"event": "last"}]
    with pytest.raises(IndexError):
        _ = first[2]
    with pytest.raises(IndexError):
        _ = first[-3]


def test_failed_tail_decode_never_changes_shared_history_or_cursor(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    path.write_bytes(b'{"event":"old"}\n')
    first = jsonl_cache.read_jsonl(path)
    key = str(path), "strict"
    original = jsonl_cache._cache[key]
    _append(path, b'{"event":"new"}\n{"event":"bad \xff"}')
    for _ in range(3):
        with pytest.raises(UnicodeDecodeError):
            jsonl_cache.read_jsonl(path)
        assert jsonl_cache._cache[key] is original
        assert original.offset == len(b'{"event":"old"}\n')
        assert original.complete == [{"event": "old"}]
        assert list(first) == [{"event": "old"}]
    replacement = tmp_path / "replacement.jsonl"
    replacement.write_bytes(b'{"event":"old"}\n{"event":"new"}\n{"event":"fixed"}\n')
    replacement.replace(path)
    assert list(jsonl_cache.read_jsonl(path)) == [
        {"event": "old"}, {"event": "new"}, {"event": "fixed"},
    ]


def test_excessively_nested_json_does_not_hide_later_records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise decoder failure without assuming a CPython C recursion limit."""
    path = tmp_path / "log.jsonl"
    nested = b"[[0]]"
    real_loads = json.loads
    rejected = []

    def loads(raw: str) -> Any:
        if raw == nested.decode("ascii"):
            rejected.append(raw)
            raise RecursionError("simulated JSON decoder recursion limit")
        return real_loads(raw)

    monkeypatch.setattr(jsonl_cache, "json", SimpleNamespace(loads=loads))
    path.write_bytes(b'{"event":"before"}\n' + nested + b'\n{"event":"after"}\n')
    assert list(jsonl_cache.read_jsonl(path)) == [
        {"event": "before"}, {"event": "after"},
    ]
    assert rejected == [nested.decode("ascii")]


def test_oversized_integer_does_not_hide_later_records(tmp_path: Path) -> None:
    limit = getattr(sys, "get_int_max_str_digits", lambda: 0)()
    if not limit:
        pytest.skip("Integer-string conversion limit is not enabled")
    path = tmp_path / "log.jsonl"
    oversized = b'{"number":' + b"1" * (limit + 1) + b"}"
    path.write_bytes(b'{"event":"before"}\n' + oversized + b'\n{"event":"after"}\n')
    assert list(jsonl_cache.read_jsonl(path)) == [
        {"event": "before"}, {"event": "after"},
    ]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows handle identity")
def test_zero_fstat_identity_still_hits_and_detects_larger_replacement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_fstat = os.fstat

    def zero_identity(fd: int) -> SimpleNamespace:
        stat = real_fstat(fd)
        return SimpleNamespace(
            st_dev=0, st_ino=0, st_mtime_ns=stat.st_mtime_ns, st_size=stat.st_size,
        )

    monkeypatch.setattr(jsonl_cache, "os", SimpleNamespace(fstat=zero_identity))
    path = tmp_path / "log.jsonl"
    path.write_bytes(b'{"event":"old"}\n')
    first = jsonl_cache.read_jsonl(path)
    assert jsonl_cache.read_jsonl(path) is first
    replacement = tmp_path / "replacement.jsonl"
    replacement.write_bytes(b'{"event":"new-and-larger"}\n')
    replacement.replace(path)
    assert list(jsonl_cache.read_jsonl(path)) == [{"event": "new-and-larger"}]
    assert list(first) == [{"event": "old"}]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ctypes lifetime")
def test_windows_identity_binding_and_pointer_type_are_reused() -> None:
    first = jsonl_cache._windows_identity_api()
    for _ in range(100):
        assert jsonl_cache._windows_identity_api() is first
    assert jsonl_cache._windows_identity_api.cache_info().currsize == 1


def _large_log(path: Path, count: int) -> None:
    path.write_bytes(b"".join(
        json.dumps({"event": "noise" if i % 10 else "hit", "worktree_id": f"wt-{i % 3}", "i": i}).encode() + b"\n"
        for i in range(count)
    ))


def test_large_log_is_never_retained_but_exact_matches_stay_correct(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jsonl_cache, "_MAX_RETAINED_BYTES", 1024)
    monkeypatch.setattr(jsonl_cache, "_SCAN_CHUNK_BYTES", 97)
    path = tmp_path / "activity.jsonl"
    _large_log(path, 2_000)
    match = {"event": "hit", "worktree_id": "wt-1"}
    expected = [rec for rec in map(json.loads, path.read_bytes().splitlines())
                if rec["event"] == "hit" and rec["worktree_id"] == "wt-1"]
    for _ in range(50):
        assert list(jsonl_cache.read_jsonl(path, match=match)) == expected
    assert not jsonl_cache._cache
    assert sum(len(query.records) for query in jsonl_cache._queries.values()) == len(expected)
    assert len(jsonl_cache.read_jsonl(path)) == 2_000
    assert not jsonl_cache._cache


def test_large_log_query_appends_scan_only_new_bytes_and_keep_provisional_tail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jsonl_cache, "_MAX_RETAINED_BYTES", 1024)
    path = tmp_path / "activity.jsonl"
    _large_log(path, 500)
    match = {"event": "hit", "worktree_id": "wt-0"}
    before = len(jsonl_cache.read_jsonl(path, match=match))
    scanned = []
    scan = jsonl_cache._scan

    def counted_scan(handle: BinaryIO, offset: int, size: int, *rest: Any) -> Any:
        scanned.append(size - offset)
        return scan(handle, offset, size, *rest)

    monkeypatch.setattr(jsonl_cache, "_scan", counted_scan)
    _append(path, b'{"event":"hit","worktree_id":"wt-0","i":"new"}\n{"event":"hit","worktree_id":"wt-0","i":"part')
    snapshot = jsonl_cache.read_jsonl(path, match=match)
    assert len(snapshot) == before + 1 and snapshot[-1]["i"] == "new"
    _append(path, b'ial"}\n')
    snapshot = jsonl_cache.read_jsonl(path, match=match)
    assert [rec["i"] for rec in snapshot[-2:]] == ["new", "partial"]
    assert max(scanned) < 200


def test_large_log_queries_are_bounded_over_many_distinct_sweeps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jsonl_cache, "_MAX_RETAINED_BYTES", 1024)
    monkeypatch.setattr(jsonl_cache, "_MAX_QUERIES", 8)
    monkeypatch.setattr(jsonl_cache, "_MAX_QUERY_RECORDS", 100)
    path = tmp_path / "activity.jsonl"
    _large_log(path, 1_000)
    for sweep in range(40):
        jsonl_cache.read_jsonl(path, match={"worktree_id": f"wt-{sweep % 3}", "event": f"hit-{sweep}"})
        _append(path, json.dumps({"event": f"hit-{sweep}", "worktree_id": f"wt-{sweep % 3}"}).encode() + b"\n")
    assert len(jsonl_cache._queries) <= 8
    assert len(jsonl_cache.read_jsonl(path, match={"event": "noise"})) == 900
    assert sum(len(query.records) for query in jsonl_cache._queries.values()) <= 100
    jsonl_cache.invalidate(path)
    assert not jsonl_cache._queries


def test_small_logs_share_a_total_retained_byte_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jsonl_cache, "_MAX_TOTAL_RETAINED_BYTES", 250)
    for i in range(10):
        path = tmp_path / f"{i}.jsonl"
        path.write_bytes(b'{"event":"x"}\n' * 7)
        assert len(jsonl_cache.read_jsonl(path)) == 7
    assert sum(entry.offset for entry in jsonl_cache._cache.values()) <= 250
    assert (str(tmp_path / "9.jsonl"), "strict") in jsonl_cache._cache


def test_non_ascii_match_value_without_prefilter_still_matches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jsonl_cache, "_MAX_RETAINED_BYTES", 16)
    path = tmp_path / "activity.jsonl"
    path.write_bytes(json.dumps({"event": "caf\u00e9/x"}).encode() + b'\n{"event":"other"}\n')
    assert [rec["event"] for rec in jsonl_cache.read_jsonl(path, match={"event": "caf\u00e9/x"})] == ["caf\u00e9/x"]


def test_provisional_tails_count_against_the_retained_byte_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jsonl_cache, "_MAX_TOTAL_RETAINED_BYTES", 250)
    for i in range(10):
        path = tmp_path / f"{i}.jsonl"
        path.write_bytes(b'{"event":"unterminated","pad":"' + b"x" * 60 + b'"}')
        assert len(jsonl_cache.read_jsonl(path)) == 1
    assert sum(len(entry.visible.tail) for entry in jsonl_cache._cache.values()) <= 3


def test_query_cache_is_bounded_by_bytes_not_only_record_count(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jsonl_cache, "_MAX_RETAINED_BYTES", 1024)
    monkeypatch.setattr(jsonl_cache, "_MAX_QUERY_BYTES", 4_000)
    monkeypatch.setattr(jsonl_cache, "_MAX_TOTAL_QUERY_BYTES", 6_000)
    path = tmp_path / "activity.jsonl"
    path.write_bytes(b"".join(
        json.dumps({"event": "hit", "worktree_id": f"wt-{i % 4}", "context": "x" * 1_000}).encode() + b"\n"
        for i in range(12)
    ) + b'{"event":"noise"}\n' * 100)
    huge = jsonl_cache.read_jsonl(path, match={"event": "hit"})
    assert len(huge) == 12
    assert not jsonl_cache._queries
    for sweep in range(20):
        assert len(jsonl_cache.read_jsonl(path, match={"event": "hit", "worktree_id": f"wt-{sweep % 4}"})) == 3
        assert sum(jsonl_cache._retained(query) for query in jsonl_cache._queries.values()) <= 6_000
    assert len(jsonl_cache._queries) == 1
    _append(path, json.dumps({"event": "hit", "worktree_id": "wt-3", "context": "y" * 900}).encode())
    assert len(jsonl_cache.read_jsonl(path, match={"event": "hit", "worktree_id": "wt-3"})) == 4
    assert sum(jsonl_cache._retained(query) for query in jsonl_cache._queries.values()) <= 6_000


def test_shared_field_cursor_matches_unshared_results_across_appends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jsonl_cache, "_MAX_RETAINED_BYTES", 1024)
    path = tmp_path / "activity.jsonl"
    _large_log(path, 600)

    def both(worktree: str) -> list[jsonl_cache._Record]:
        match = {"event": "hit", "worktree_id": worktree}
        shared = list(jsonl_cache.read_jsonl(path, match=match, shared=("event",)))
        assert shared == list(jsonl_cache.read_jsonl(path, match=match))
        return shared

    assert len(both("wt-1")) == 20
    _append(path, b'{"event":"hit","worktree_id":"wt-1","i":"new"}\n{"event":"hit","worktree_id":"wt-1","i":"part')
    assert both("wt-1")[-1]["i"] == "new"
    _append(path, b'ial"}\n')
    assert [rec["i"] for rec in both("wt-1")[-2:]] == ["new", "partial"]
    assert both("wt-missing") == []
    path.write_bytes(b'{"event":"hit","worktree_id":"wt-1","i":"replaced"}\n' + b'{"event":"noise"}\n' * 100)
    assert [rec["i"] for rec in both("wt-1")] == ["replaced"]


@pytest.mark.parametrize(("limit", "value"), [("_MAX_QUERY_RECORDS", 100), ("_MAX_QUERY_BYTES", 4_000)])
def test_oversized_shared_scan_falls_back_to_bounded_per_value_cursors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str, value: int,
) -> None:
    monkeypatch.setattr(jsonl_cache, "_MAX_RETAINED_BYTES", 1024)
    monkeypatch.setattr(jsonl_cache, limit, value)
    path = tmp_path / "activity.jsonl"
    _large_log(path, 1_500)
    scanned: list[tuple[str, ...]] = []
    scan = jsonl_cache._scan

    def counted_scan(handle: BinaryIO, offset: int, size: int, errors: str, fields: tuple[str, ...], values: tuple[str, ...]) -> Any:
        scanned.append(fields)
        return scan(handle, offset, size, errors, fields, values)

    monkeypatch.setattr(jsonl_cache, "_scan", counted_scan)
    for _ in range(3):
        for worktree in ("wt-0", "wt-1"):
            got = jsonl_cache.read_jsonl(path, match={"event": "hit", "worktree_id": worktree}, shared=("event",))
            assert len(got) == 50 and {rec["worktree_id"] for rec in got} == {worktree}
    # One shared scan proves the event's 150 hits too large to retain; each
    # worktree then keeps its own bounded cursor instead of retrying it.
    assert scanned == [("event",), ("event", "worktree_id"), ("event", "worktree_id")]
    assert sorted(len(query.records) for query in jsonl_cache._queries.values()) == [50, 50]
    path.write_bytes(b'{"event":"hit","worktree_id":"wt-0"}\n' + b'{"event":"noise"}\n' * 100)
    assert len(jsonl_cache.read_jsonl(path, match={"event": "hit", "worktree_id": "wt-0"}, shared=("event",))) == 1
    assert scanned[-1] == ("event",)


@pytest.mark.parametrize("shared", [(), ("event",)])
@pytest.mark.parametrize("threshold", [1 << 30, 16])
def test_non_object_records_never_match_exact_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, threshold: int, shared: tuple[str, ...],
) -> None:
    monkeypatch.setattr(jsonl_cache, "_MAX_RETAINED_BYTES", threshold)
    path = tmp_path / "activity.jsonl"
    path.write_bytes(b'["hit"]\n{"event":"hit","worktree_id":"wt-1","i":1}\n"hit"\n{"event":"hit","worktree_id":"wt-2"}\n')
    got = jsonl_cache.read_jsonl(path, match={"event": "hit", "worktree_id": "wt-1"}, shared=shared)
    assert [rec["i"] for rec in got] == [1]


@pytest.mark.parametrize(("per_event", "expected"), [
    # Both shared cursors fit within their share of the aggregate budget.
    (18, [("event",)] * 2),
    # Each fits a per-query cursor but not both together: fall back to
    # per-worktree cursors instead of evicting one another on every call.
    (60, [("event",)] * 2 + [("event", "worktree_id")] * 4),
])
def test_alternating_shared_cursors_stay_within_the_aggregate_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, per_event: int, expected: list[tuple[str, ...]],
) -> None:
    monkeypatch.setattr(jsonl_cache, "_MAX_RETAINED_BYTES", 1024)
    monkeypatch.setattr(jsonl_cache, "_MAX_QUERY_RECORDS", 100)
    path = tmp_path / "activity.jsonl"
    path.write_bytes(b"".join(
        json.dumps({"event": event, "worktree_id": f"wt-{i % 6}", "i": i}).encode() + b"\n"
        for i in range(per_event) for event in ("spawn", "retire")
    ) + b'{"event":"noise"}\n' * 100)
    scanned: list[tuple[str, ...]] = []
    scan = jsonl_cache._scan

    def counted_scan(handle: BinaryIO, offset: int, size: int, errors: str, fields: tuple[str, ...], values: tuple[str, ...]) -> Any:
        scanned.append(fields)
        return scan(handle, offset, size, errors, fields, values)

    monkeypatch.setattr(jsonl_cache, "_scan", counted_scan)
    for _ in range(3):
        for worktree in ("wt-0", "wt-1"):
            for event in ("spawn", "retire"):
                got = jsonl_cache.read_jsonl(path, match={"event": event, "worktree_id": worktree}, shared=("event",))
                assert len(got) == per_event // 6
    assert scanned == expected


def _counting_scans(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    scanned: list[tuple[str, ...]] = []
    scan = jsonl_cache._scan

    def counted_scan(handle: BinaryIO, offset: int, size: int, errors: str, fields: tuple[str, ...], values: tuple[str, ...]) -> Any:
        scanned.append(fields)
        return scan(handle, offset, size, errors, fields, values)

    monkeypatch.setattr(jsonl_cache, "_scan", counted_scan)
    return scanned


def test_five_shared_cursors_that_fit_alone_but_not_together_stop_rescanning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Pending-handoff monitoring reads five event names; each history fits a
    # single shared cursor but all five exceed the aggregate query budget.
    monkeypatch.setattr(jsonl_cache, "_MAX_RETAINED_BYTES", 1024)
    monkeypatch.setattr(jsonl_cache, "_MAX_QUERY_RECORDS", 100)
    events = [f"e{n}" for n in range(5)]
    path = tmp_path / "activity.jsonl"
    path.write_bytes(b"".join(
        json.dumps({"event": event, "worktree_id": f"wt-{i % 2}", "i": i}).encode() + b"\n"
        for i in range(22) for event in events
    ) + b'{"event":"noise"}\n' * 100)
    scanned = _counting_scans(monkeypatch)
    for _ in range(4):
        for event in events:
            got = jsonl_cache.read_jsonl(path, match={"event": event, "worktree_id": "wt-0"}, shared=("event",))
            assert len(got) == 11 and {rec["event"] for rec in got} == {event}
        assert sum(len(query.visible) for query in jsonl_cache._queries.values()) <= 100
    assert scanned == [("event",)] * 5 + [("event", "worktree_id")] * 3


def test_shared_cursor_evicted_by_other_cursors_is_not_rebuilt_each_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(jsonl_cache, "_MAX_RETAINED_BYTES", 1024)
    monkeypatch.setattr(jsonl_cache, "_MAX_QUERY_RECORDS", 100)
    path = tmp_path / "activity.jsonl"
    path.write_bytes(b"".join(
        json.dumps({"event": "hit", "worktree_id": f"wt-{i % 2}", "i": i}).encode() + b"\n" for i in range(40)
    ) + b'{"event":"other"}\n' * 70)
    scanned = _counting_scans(monkeypatch)
    for _ in range(4):
        got = jsonl_cache.read_jsonl(path, match={"event": "hit", "worktree_id": "wt-0"}, shared=("event",))
        assert len(got) == 20
        assert len(jsonl_cache.read_jsonl(path, match={"event": "other"})) == 70
    # The unshared cursor evicts the shared one; it then narrows to its value
    # instead of rebuilding and evicting the other cursor on every sweep.
    assert scanned == [("event",), ("event",), ("event", "worktree_id")]
    _append(path, b'{"event":"hit","worktree_id":"wt-0","i":"new"}\n')
    got = jsonl_cache.read_jsonl(path, match={"event": "hit", "worktree_id": "wt-0"}, shared=("event",))
    assert got[-1]["i"] == "new"
    path.write_bytes(b'{"event":"hit","worktree_id":"wt-0"}\n' + b'{"event":"noise"}\n' * 100)
    assert len(jsonl_cache.read_jsonl(path, match={"event": "hit", "worktree_id": "wt-0"}, shared=("event",))) == 1
    assert scanned[-1] == ("event",)


@pytest.mark.parametrize("threshold", [1 << 30, 16])
def test_unicode_escaped_values_match_on_both_sides_of_the_size_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, threshold: int,
) -> None:
    monkeypatch.setattr(jsonl_cache, "_MAX_RETAINED_BYTES", threshold)
    path = tmp_path / "activity.jsonl"
    path.write_bytes(
        b'{"event":"h\\u0069t","i":1}\n{"event":"hit","i":2}\n{"event":"miss\\u00e9","i":3}\n'
        b'{"event":"\\u0068it","i":4}'
    )
    assert [rec["i"] for rec in jsonl_cache.read_jsonl(path, match={"event": "hit"})] == [1, 2, 4]


@pytest.mark.parametrize("errors", ["ignore", "replace"])
@pytest.mark.parametrize("threshold", [1 << 30, 16])
def test_invalid_bytes_match_alike_on_both_sides_of_the_size_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, threshold: int, errors: str,
) -> None:
    monkeypatch.setattr(jsonl_cache, "_MAX_RETAINED_BYTES", threshold)
    path = tmp_path / "activity.jsonl"
    path.write_bytes(b'{"event":"h\xffit","i":1}\n{"event":"hit","i":2}\n')
    expected = [1, 2] if errors == "ignore" else [2]
    assert [rec["i"] for rec in jsonl_cache.read_jsonl(path, errors=errors, match={"event": "hit"})] == expected


@pytest.mark.parametrize("payload", [
    b'{"event":"miss\xff","i":1}\n{"event":"hit","i":2}\n',
    b'{"event":"hit","i":2}\n{"event":"miss\xff","i":1}',
])
@pytest.mark.parametrize("threshold", [1 << 30, 16])
def test_strict_rejects_invalid_nonmatching_bytes_on_both_sides_of_the_size_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, threshold: int, payload: bytes,
) -> None:
    monkeypatch.setattr(jsonl_cache, "_MAX_RETAINED_BYTES", threshold)
    path = tmp_path / "activity.jsonl"
    path.write_bytes(payload)
    with pytest.raises(UnicodeDecodeError):
        jsonl_cache.read_jsonl(path, match={"event": "hit"})
