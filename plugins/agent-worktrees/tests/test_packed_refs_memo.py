"""Exact-content parse reuse preserves fresh reads and caller-owned results."""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent_worktrees import git_classification_memo as memo

pytestmark = [pytest.mark.portfolio_tier("T1"), pytest.mark.effect("filesystem")]

_NAME = "refs/heads/example"
_BASE = "a" * 40
_MOVED = "b" * 40


@pytest.fixture(autouse=True)
def fresh_memo() -> Iterator[None]:
    memo.clear()
    yield
    memo.clear()


def _write(common: Path, oid: str) -> str:
    common.mkdir(exist_ok=True)
    text = f"{oid} {_NAME}\n"
    (common / "packed-refs").write_text(text, encoding="utf-8")
    return text


def _observe_parses(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    parsed: list[str] = []
    original = memo._parse_packed_refs

    def parse(text: str) -> dict[str, str]:
        parsed.append(text)
        return original(text)

    monkeypatch.setattr(memo, "_parse_packed_refs", parse)
    return parsed


def test_reuse_still_reads_each_call_and_isolates_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = _write(tmp_path, _BASE)
    parsed = _observe_parses(monkeypatch)
    reads: list[Path] = []
    original_read = Path.read_text

    def read(path: Path, *, encoding: str | None = None) -> str:
        reads.append(path)
        return original_read(path, encoding=encoding)

    monkeypatch.setattr(Path, "read_text", read)
    first = memo._packed_refs(tmp_path)
    assert first is not None
    assert first == {_NAME: _BASE}
    first[_NAME] = _MOVED
    first["refs/heads/caller-only"] = _MOVED
    assert memo._packed_refs(tmp_path) == {_NAME: _BASE}
    assert memo._packed_refs(tmp_path) == {_NAME: _BASE}
    assert reads == [tmp_path / "packed-refs"] * 3
    assert parsed == [text]


def test_same_size_and_mtime_replacement_is_observed(tmp_path: Path) -> None:
    _write(tmp_path, _BASE)
    packed = tmp_path / "packed-refs"
    before = packed.stat()
    assert memo._packed_refs(tmp_path) == {_NAME: _BASE}

    _write(tmp_path, _MOVED)
    os.utime(packed, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = packed.stat()
    assert (after.st_mtime_ns, after.st_size) == (before.st_mtime_ns, before.st_size)
    assert memo._packed_refs(tmp_path) == {_NAME: _MOVED}


@pytest.mark.parametrize("failure", ["missing", "decode", "directory"])
def test_read_failure_never_reuses_previous_success(tmp_path: Path, failure: str) -> None:
    _write(tmp_path, _BASE)
    assert memo._packed_refs(tmp_path) == {_NAME: _BASE}
    packed = tmp_path / "packed-refs"
    packed.unlink()
    if failure == "decode":
        packed.write_bytes(b"\xff")
    elif failure == "directory":
        packed.mkdir()

    assert memo._packed_refs(tmp_path) == ({} if failure == "missing" else None)
    if failure == "directory":
        packed.rmdir()
    _write(tmp_path, _MOVED)
    assert memo._packed_refs(tmp_path) == {_NAME: _MOVED}


def test_least_recently_used_text_is_evicted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    parsed = _observe_parses(monkeypatch)
    roots = [tmp_path / str(index) for index in range(3)]
    texts = [_write(root, str(index) * 40) for index, root in enumerate(roots)]
    for index in (0, 1, 0, 2, 1):
        assert memo._packed_refs(roots[index]) == {_NAME: str(index) * 40}
        assert memo._cached_packed_refs.cache_info().currsize <= 2
    assert parsed == [texts[index] for index in (0, 1, 2, 1)]


def test_oversized_text_bypasses_reuse_without_evicting_small_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = _write(tmp_path, _BASE)
    monkeypatch.setattr(memo, "_PACKED_REFS_MAX_CHARS", len(text))
    parsed = _observe_parses(monkeypatch)
    assert memo._packed_refs(tmp_path) == {_NAME: _BASE}
    (tmp_path / "packed-refs").write_text(text + "\n", encoding="utf-8")
    for _ in range(2):
        assert memo._packed_refs(tmp_path) == {_NAME: _BASE}
    (tmp_path / "packed-refs").write_text(text, encoding="utf-8")
    assert memo._packed_refs(tmp_path) == {_NAME: _BASE}
    assert parsed == [text, text + "\n", text + "\n"]


@pytest.mark.parametrize("indices", [(0, 1, 2), (0, 0, 1)])
def test_overlapping_misses_preserve_text_result_pairs_and_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, indices: tuple[int, int, int],
) -> None:
    original = memo._parse_packed_refs
    rendezvous = threading.Barrier(3, timeout=5)

    def parse(text: str) -> dict[str, str]:
        rendezvous.wait()
        return original(text)

    # Seed both slots so the overlapping misses also exercise eviction.
    for index in range(2):
        root = tmp_path / f"seed-{index}"
        _write(root, str(index) * 40)
        assert memo._packed_refs(root) == {_NAME: str(index) * 40}
    roots = [tmp_path / f"caller-{index}" for index in range(3)]
    for index, root in enumerate(roots):
        _write(root, str(index + 2) * 40)

    with monkeypatch.context() as patch:
        patch.setattr(memo, "_parse_packed_refs", parse)
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(memo._packed_refs, [roots[index] for index in indices]))

    assert memo._cached_packed_refs.cache_info().currsize == 2
    for result, index in zip(results, indices, strict=True):
        assert result is not None
        assert result == {_NAME: str(index + 2) * 40}
        result[_NAME] = _MOVED
    for root, index in zip(roots, range(3), strict=True):
        assert memo._packed_refs(root) == {_NAME: str(index + 2) * 40}
