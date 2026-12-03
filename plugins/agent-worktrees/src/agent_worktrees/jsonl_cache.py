"""Bounded-snapshot, incremental reads of append-only lifecycle logs.

Appends decode only new bytes, not the entire history. Atomic replacements,
truncation, and same-size modifications restart the reader. Writers must append
or replace atomically; arbitrary in-place edits followed by growth are not an
append-only log operation.

Results are read-only cache values. Public readers copy their final selected
records before returning them. Each file read stops at its opening size, even
when another process keeps appending. Unterminated lines remain provisional and
are revisited on the next append, preserving visibility of valid EOF records
without losing records completed across multiple writes.

Retained history is bounded by bytes, not just by file count. A log larger
than ``_MAX_RETAINED_BYTES`` (the machine-global activity log is routinely
hundreds of megabytes) is never decoded into the shared history cache: a
long-lived resident would otherwise hold every decoded record for the life of
the process. Exact-match reads of such a log instead stream it in chunks,
decode only candidate lines, and retain an incremental cursor plus the
matching records for a bounded number of recent queries. Retained query
results are bounded by count and by the raw bytes of their source lines.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
from collections import OrderedDict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import islice
from pathlib import Path
from typing import Any, BinaryIO, overload

_Stamp = tuple[int, int, int, int]
_Record = dict[str, Any]
_cache_lock = threading.Lock()
_MAX_FILES = 64
_MAX_INDEXES = 8
_MAX_RETAINED_BYTES = 8 * 1024 * 1024
_MAX_TOTAL_RETAINED_BYTES = 32 * 1024 * 1024
_MAX_QUERIES = 256
_MAX_QUERY_RECORDS = 50_000
_MAX_QUERY_BYTES = 8 * 1024 * 1024
_MAX_TOTAL_QUERY_BYTES = 32 * 1024 * 1024
# Shared cursors together may retain only this fraction of the aggregate query
# budget, leaving the rest for the per-value cursors that replace any that do
# not fit, so neither evicts the other on every alternating call.
_SHARED_BUDGET_DIVISOR = 2
_ESCAPE = b"\\u"
# Error handlers that never delete bytes, so a decoded match implies its raw needle.
_PREFILTER_ERRORS = frozenset({"strict", "replace"})
_SCAN_CHUNK_BYTES = 4 * 1024 * 1024
log = logging.getLogger(__name__)


@dataclass
class _Index:
    buckets: dict[tuple[str, ...], list[_Record]] = field(default_factory=dict)
    length: int = 0


@dataclass
class _Entry:
    stamp: _Stamp
    offset: int
    complete: list[_Record]
    visible: "_Snapshot"
    indexes: OrderedDict[tuple[str, ...], _Index] = field(default_factory=OrderedDict)


@dataclass(frozen=True)
class _Snapshot(Sequence[_Record]):
    """A fixed-length view of appendable history, with a provisional EOF tail."""

    records: list[_Record]
    length: int
    tail: tuple[_Record, ...] = ()

    def __len__(self) -> int:
        return self.length + len(self.tail)

    @overload
    def __getitem__(self, index: int) -> _Record: ...

    @overload
    def __getitem__(self, index: slice) -> list[_Record]: ...

    def __getitem__(self, index: int | slice) -> _Record | list[_Record]:
        if isinstance(index, slice):
            return [self[i] for i in range(*index.indices(len(self)))]
        if index < 0:
            index += len(self)
        if index < 0 or index >= len(self):
            raise IndexError(index)
        return self.records[index] if index < self.length else self.tail[index - self.length]

    def __iter__(self) -> Iterator[_Record]:
        yield from islice(self.records, self.length)
        yield from self.tail


@dataclass
class _Query:
    stamp: _Stamp
    offset: int
    records: list[_Record]
    visible: _Snapshot
    size: int
    indexes: OrderedDict[tuple[str, ...], _Index] = field(default_factory=OrderedDict)


_QueryKey = tuple[str, str, tuple[str, ...], tuple[str, ...]]
_cache: OrderedDict[tuple[str, str], _Entry] = OrderedDict()
_queries: OrderedDict[_QueryKey, _Query] = OrderedDict()
# Shared scans too large to retain: file identity and size when measured. An
# appended file stays too large; a replaced or shrunken one is measured again.
_oversized: OrderedDict[_QueryKey, tuple[int, int, int]] = OrderedDict()
# Admitted shared cursors and the file identity each was built from; one
# missing from ``_queries`` for the same file was evicted, not invalidated.
_shared: OrderedDict[_QueryKey, tuple[int, int]] = OrderedDict()


@lru_cache(maxsize=1)
def _windows_identity_api() -> tuple[Any, Any]:
    """Reuse the DLL binding and ctypes pointer type for the process lifetime."""
    import ctypes
    from ctypes import wintypes

    class FileInformation(ctypes.Structure):
        _fields_ = [
            ("attributes", wintypes.DWORD),
            ("created", wintypes.FILETIME),
            ("accessed", wintypes.FILETIME),
            ("written", wintypes.FILETIME),
            ("volume", wintypes.DWORD),
            ("size_high", wintypes.DWORD),
            ("size_low", wintypes.DWORD),
            ("links", wintypes.DWORD),
            ("index_high", wintypes.DWORD),
            ("index_low", wintypes.DWORD),
        ]

    api = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True).GetFileInformationByHandle
    api.argtypes = [wintypes.HANDLE, ctypes.POINTER(FileInformation)]
    api.restype = wintypes.BOOL
    return api, FileInformation


def _stamp(handle: BinaryIO) -> _Stamp:
    stat = os.fstat(handle.fileno())
    identity = stat.st_dev, stat.st_ino
    if sys.platform == "win32":
        # Python 3.10 fstat reports zero device/inode on Windows. Obtain file
        # identity from the actual open handle, never a potentially replaced path.
        import ctypes
        import msvcrt

        api, FileInformation = _windows_identity_api()
        info = FileInformation()
        if not api(msvcrt.get_osfhandle(handle.fileno()), ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        identity = info.volume, (info.index_high << 32) | info.index_low
    return identity[0], identity[1], stat.st_mtime_ns, stat.st_size


def _read_snapshot(handle: BinaryIO, offset: int, size: int) -> bytes:
    handle.seek(offset)
    return handle.read(max(0, size - offset))


def _decode(raw: bytes, errors: str) -> list[_Record]:
    out: list[_Record] = []
    for raw_line in raw.split(b"\n"):
        line = raw_line.decode("utf-8", errors=errors)
        if not line.strip():
            continue
        try:
            out.append(json.loads(line))
        except (ValueError, RecursionError):
            continue
    return out


def _index_key(rec: object, fields: tuple[str, ...]) -> tuple[str, ...] | None:
    # Valid JSON need not be an object; a non-object line never matches a field.
    if not isinstance(rec, dict):
        return None
    values: list[str] = []
    for name in fields:
        value = rec.get(name)
        if not isinstance(value, str):
            return None
        values.append(value)
    return tuple(values)


def _matching_snapshot(entry: _Entry, match: dict[str, str] | None) -> _Snapshot:
    if not match:
        return entry.visible
    return _indexed(entry.indexes, entry.visible, match)


def _indexed(
    indexes: OrderedDict[tuple[str, ...], _Index], visible: _Snapshot, match: dict[str, str],
) -> _Snapshot:
    """Select ``match`` from appendable history through lazy, bounded indexes."""
    fields = tuple(sorted(match))
    index = indexes.setdefault(fields, _Index())
    # Direct indexing avoids islice's O(history) skip on every append.
    for position in range(index.length, visible.length):
        rec = visible.records[position]
        key = _index_key(rec, fields)
        if key is not None:
            index.buckets.setdefault(key, []).append(rec)
        index.length = position + 1
    indexes.move_to_end(fields)
    while len(indexes) > _MAX_INDEXES:
        indexes.popitem(last=False)
    values = tuple(match[name] for name in fields)
    records = index.buckets.get(values, [])
    tail = tuple(rec for rec in visible.tail if _index_key(rec, fields) == values)
    return _Snapshot(records, len(records), tail)


def read_jsonl(
    path: Path, *, errors: str = "strict", match: dict[str, str] | None = None,
    shared: tuple[str, ...] = (),
) -> Sequence[_Record]:
    """Return a read-only parsed snapshot, reusing complete lines on append.

    File identity is observed on the opened handle, not inferred from a path
    stat preceding open. A replaced path therefore never labels old bytes with
    the new file's identity. Serializing cache fills also prevents an older
    concurrent reader from overwriting a newer cursor. Exact string-field
    matches use bounded, lazy indexes extended only with new complete records.

    ``shared`` names ``match`` fields with a small value vocabulary. It changes
    only caching, never the result: a log too large to retain is scanned once
    per shared value, and the remaining fields select from lazy indexes over
    that one cursor. Callers with many distinct values for the other fields
    then stay within the bounded query cache instead of rescanning per value.
    """
    key = str(path), errors
    with _cache_lock:
        previous = _cache.get(key)
        try:
            with path.open("rb") as handle:
                stamp = _stamp(handle)
                if stamp[3] > _MAX_RETAINED_BYTES:
                    _cache.pop(key, None)
                    return _read_unretained(handle, key, stamp, match, shared)
                if previous is not None and previous.stamp == stamp:
                    _cache.move_to_end(key)
                    return _matching_snapshot(previous, match)
                base = (
                    previous
                    if previous is not None
                    and previous.stamp[:2] == stamp[:2]
                    and stamp[3] > previous.stamp[3]
                    else None
                )
                offset = base.offset if base is not None else 0
                raw = _read_snapshot(handle, offset, stamp[3])
        except FileNotFoundError:
            _cache.pop(key, None)
            _drop_queries(str(path))
            return []
        except OSError:
            _cache.pop(key, None)
            _drop_queries(str(path))
            log.warning("Unable to read lifecycle log %s", path, exc_info=True)
            return []
        # A truncation racing the bounded read cannot publish a misleading
        # cursor; let the next call retry against a fresh opening snapshot.
        if len(raw) != stamp[3] - offset:
            _cache.pop(key, None)
            log.warning("Lifecycle log changed size while reading %s", path)
            return []
        boundary = raw.rfind(b"\n") + 1
        decoded = _decode(raw[:boundary], errors)
        tail: list[_Record] = []
        if boundary < len(raw):
            try:
                tail = _decode(raw[boundary:], errors)
            except UnicodeDecodeError as exc:
                if exc.reason != "unexpected end of data":
                    raise
        # Publish shared history only after every fallible decode succeeds.
        # A failed tail must not append duplicate complete records on retry.
        if base is not None:
            complete = base.complete
            complete.extend(decoded)
        else:
            complete = decoded
        visible = _Snapshot(complete, len(complete), tuple(tail))
        entry = _Entry(
            stamp, offset + boundary, complete, visible,
            base.indexes if base is not None else OrderedDict(),
        )
        _cache[key] = entry
        _cache.move_to_end(key)
        _drop_queries(str(path))
        # Count the opening size: the provisional tail is retained decoded too.
        retained = sum(cached.stamp[3] for cached in _cache.values())
        while len(_cache) > _MAX_FILES or (len(_cache) > 1 and retained > _MAX_TOTAL_RETAINED_BYTES):
            retained -= _cache.popitem(last=False)[1].stamp[3]
        return _matching_snapshot(entry, match)


def _needle(value: str) -> bytes | None:
    """Quoted raw bytes every JSON encoding of ``value`` must contain, if knowable."""
    if value.isascii() and value.isprintable() and not any(c in value for c in '"\\/'):
        return b'"' + value.encode("ascii") + b'"'
    return None


def _candidates(data: bytes, needles: list[bytes]) -> Iterator[bytes]:
    """Yield complete lines of ``data`` that may match every needle.

    A line containing a ``\\u`` escape may spell a needle character as an
    escape, so it is always a candidate; decoding settles the exact match.
    """
    if not needles:
        yield from data.split(b"\n")
        return
    first, rest = needles[0], needles[1:]
    lines: dict[int, int] = {}
    for probe in (first, _ESCAPE):
        position = data.find(probe)
        while position >= 0:
            start = data.rfind(b"\n", 0, position) + 1
            end = data.find(b"\n", position)
            end = len(data) if end < 0 else end
            lines[start] = end
            position = data.find(probe, end + 1)
    for start in sorted(lines):
        line = data[start:lines[start]]
        if _ESCAPE in line or all(needle in line for needle in rest):
            yield line


def _scan(
    handle: BinaryIO, offset: int, size: int, errors: str,
    fields: tuple[str, ...], values: tuple[str, ...],
) -> tuple[list[_Record], int, list[_Record], int, int] | None:
    """Decode matching records between ``offset`` and ``size`` without retaining the rest.

    Returns ``(complete, new_offset, tail, complete_bytes, tail_bytes)``, where
    the byte counts are the raw source lengths of the kept records, or ``None``
    when the file shrank while being read.
    """
    needles = (
        [needle for needle in map(_needle, values) if needle is not None]
        if errors in _PREFILTER_ERRORS else []
    )
    handle.seek(offset)
    remaining = max(0, size - offset)
    carry = b""
    complete: list[_Record] = []
    complete_bytes = 0
    consumed = offset

    def keep(records: list[_Record]) -> list[_Record]:
        return [rec for rec in records if not fields or _index_key(rec, fields) == values]

    while remaining:
        chunk = handle.read(min(_SCAN_CHUNK_BYTES, remaining))
        if not chunk:
            return None
        remaining -= len(chunk)
        data = carry + chunk
        boundary = data.rfind(b"\n") + 1
        if boundary:
            if errors == "strict" and needles:
                # Lines the prefilter skips must still fail like the small-file reader.
                data[:boundary].decode("utf-8")
            for line in _candidates(data[:boundary], needles):
                kept = keep(_decode(line, errors))
                if kept:
                    complete.extend(kept)
                    complete_bytes += len(line)
            consumed += boundary
        carry = data[boundary:]
    tail: list[_Record] = []
    if carry and (
        not needles or errors == "strict"
        or _ESCAPE in carry or all(needle in carry for needle in needles)
    ):
        try:
            tail = keep(_decode(carry, errors))
        except UnicodeDecodeError as exc:
            if exc.reason != "unexpected end of data":
                raise
    return complete, consumed, tail, complete_bytes, len(carry) if tail else 0


def _read_unretained(
    handle: BinaryIO, key: tuple[str, str], stamp: _Stamp, match: dict[str, str] | None,
    shared: tuple[str, ...] = (),
) -> Sequence[_Record]:
    """Read a log too large to retain; caller holds ``_cache_lock``."""
    if not match:
        scanned = _scan(handle, 0, stamp[3], key[1], (), ())
        if scanned is None:
            log.warning("Lifecycle log changed size while reading %s", key[0])
            return []
        complete, _, tail, _, _ = scanned
        return _Snapshot(complete, len(complete), tuple(tail))
    narrowed = {name: match[name] for name in sorted(set(shared) & set(match))}
    rest = {name: value for name, value in match.items() if name not in narrowed}
    if not narrowed or not rest:
        return _advance(handle, key, stamp, match)[0] or []
    shared_key = _query_key(key, narrowed)
    measured = _oversized.get(shared_key)
    if measured is None or measured[:2] != stamp[:2] or stamp[3] < measured[2]:
        visible: _Snapshot | None = None
        # Rebuilding a cursor evicted from the same file would rescan it on
        # every call that alternates with the cursors that displaced it.
        if shared_key in _queries or _shared.get(shared_key) != stamp[:2]:
            records, size = _shared_retained(shared_key)
            visible, query = _advance(
                handle, key, stamp, narrowed,
                max_records=max(0, _MAX_QUERY_RECORDS // _SHARED_BUDGET_DIVISOR - records),
                max_bytes=max(0, min(
                    _MAX_QUERY_BYTES, _MAX_TOTAL_QUERY_BYTES // _SHARED_BUDGET_DIVISOR - size,
                )),
            )
            if query is not None:
                _shared[shared_key] = stamp[:2]
                _shared.move_to_end(shared_key)
                while len(_shared) > _MAX_QUERIES:
                    _shared.popitem(last=False)
                return _indexed(query.indexes, query.visible, rest)
            if visible is None:
                return []
        _shared.pop(shared_key, None)
        _oversized[shared_key] = (stamp[0], stamp[1], stamp[3])
        _oversized.move_to_end(shared_key)
        while len(_oversized) > _MAX_QUERIES:
            _oversized.popitem(last=False)
        if visible is not None:
            # Answer this call from the scan already made; later calls use the
            # per-value cursors below, which stay small enough to retain.
            fields = tuple(sorted(rest))
            values = tuple(rest[name] for name in fields)
            kept = [rec for rec in visible if _index_key(rec, fields) == values]
            return _Snapshot(kept, len(kept))
    return _advance(handle, key, stamp, match)[0] or []


def _shared_retained(exclude: _QueryKey) -> tuple[int, int]:
    """Records and raw bytes retained by the other admitted shared cursors."""
    records = size = 0
    for query_key in _shared:
        query = _queries.get(query_key)
        if query is not None and query_key != exclude:
            records += len(query.visible)
            size += _retained(query)
    return records, size


def _query_key(key: tuple[str, str], match: dict[str, str]) -> _QueryKey:
    fields = tuple(sorted(match))
    return (*key, fields, tuple(match[name] for name in fields))


def _advance(
    handle: BinaryIO, key: tuple[str, str], stamp: _Stamp, match: dict[str, str],
    *, max_records: int | None = None, max_bytes: int | None = None,
) -> tuple[_Snapshot | None, _Query | None]:
    """Advance one query cursor to ``stamp``.

    Returns the visible snapshot (``None`` when the file shrank while being
    read) and the retained query (``None`` when larger than ``max_records``
    or ``max_bytes``, by default the per-query limits, to keep).
    """
    max_records = _MAX_QUERY_RECORDS if max_records is None else max_records
    max_bytes = _MAX_QUERY_BYTES if max_bytes is None else max_bytes
    query_key = _query_key(key, match)
    fields, values = query_key[2], query_key[3]
    previous = _queries.get(query_key)
    if previous is not None and previous.stamp == stamp:
        _queries.move_to_end(query_key)
        return previous.visible, previous
    base = (
        previous
        if previous is not None
        and previous.stamp[:2] == stamp[:2]
        and stamp[3] > previous.stamp[3]
        else None
    )
    offset = base.offset if base is not None else 0
    scanned = _scan(handle, offset, stamp[3], key[1], fields, values)
    if scanned is None:
        _queries.pop(query_key, None)
        log.warning("Lifecycle log changed size while reading %s", key[0])
        return None, None
    decoded, consumed, tail, decoded_bytes, tail_bytes = scanned
    records = base.records if base is not None else []
    records.extend(decoded)
    complete_bytes = (base.size if base is not None else 0) + decoded_bytes
    visible = _Snapshot(records, len(records), tuple(tail))
    size = complete_bytes + tail_bytes
    if len(records) > max_records or size > max_bytes:
        # Too large to keep: answer this call, then rescan from scratch next time.
        _queries.pop(query_key, None)
        return visible, None
    query = _Query(
        stamp, consumed, records, visible, complete_bytes,
        base.indexes if base is not None else OrderedDict(),
    )
    _queries[query_key] = query
    _queries.move_to_end(query_key)
    count = sum(len(cached.visible) for cached in _queries.values())
    retained = sum(_retained(cached) for cached in _queries.values())
    while len(_queries) > _MAX_QUERIES or count > _MAX_QUERY_RECORDS or retained > _MAX_TOTAL_QUERY_BYTES:
        evicted = _queries.popitem(last=False)[1]
        count -= len(evicted.visible)
        retained -= _retained(evicted)
    # Even if bounded eviction already dropped it, this call may use its indexes.
    return visible, query


def _retained(query: _Query) -> int:
    """Raw source bytes behind a cached query, including its provisional tail."""
    return query.size + query.stamp[3] - query.offset if query.visible.tail else query.size


def _drop_queries(path: str) -> None:
    for query_key in tuple(_queries):
        if query_key[0] == path:
            _queries.pop(query_key, None)
    for query_key in tuple(_oversized):
        if query_key[0] == path:
            _oversized.pop(query_key, None)
    for query_key in tuple(_shared):
        if query_key[0] == path:
            _shared.pop(query_key, None)


def clear() -> None:
    """Drop all process-local reader state."""
    with _cache_lock:
        _cache.clear()
        _queries.clear()
        _oversized.clear()
        _shared.clear()


def invalidate(path: Path) -> None:
    """Drop this process's cursors for a path; other processes stat identity."""
    with _cache_lock:
        for key in tuple(_cache):
            if key[0] == str(path):
                _cache.pop(key, None)
        _drop_queries(str(path))
