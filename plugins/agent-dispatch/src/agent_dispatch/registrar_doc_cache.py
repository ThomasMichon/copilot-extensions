"""Stat-validated document read/decode cache for registrar declaration files.

Repeated supervisor reconcile cycles (e.g. every 5 s during active pool
publication) otherwise reopen and re-parse every unchanged YAML/JSON
declaration document from disk. This cache keys entries by full file identity
``(path, st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns)`` and validates
the stat identity before and after reading so any edit, rename, replacement,
or mid-read mutation is detected immediately.
"""

from __future__ import annotations

import collections
import copy
import os
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

MAX_ENTRIES = 256

_FileIdentity = tuple[str, int, int, int, int, int]
_lock = threading.Lock()
_cache: collections.OrderedDict[_FileIdentity, tuple[str, dict[str, Any]]] = collections.OrderedDict()


def yaml_safe_load(text: str) -> Any:
    """Parse YAML using C-accelerated ``CSafeLoader`` when available."""
    import yaml

    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    return yaml.load(text, Loader=loader)


def _stat_identity(path: Path) -> _FileIdentity | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    norm = os.path.normcase(os.path.abspath(str(path)))
    return (norm, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def read_and_decode_document(
    path: Path,
    suffix: str,
    decode_fn: Callable[[str, str], Mapping[str, Any]],
) -> tuple[str, dict[str, Any]]:
    """Read and decode ``path``, reusing cached ``(text, mapping)`` while stat identity holds.

    Errors (``OSError``, ``UnicodeError``, decode errors) are never cached.
    Callers receive an isolated deep copy of the decoded mapping so in-place
    mutations cannot corrupt cached entries.
    """
    before = _stat_identity(path)
    if before is not None:
        with _lock:
            cached = _cache.get(before)
            if cached is not None:
                _cache.move_to_end(before)
                text, data = cached
                return text, copy.deepcopy(data)

    text = path.read_text(encoding="utf-8")
    data = dict(decode_fn(text, suffix))

    if before is not None and _stat_identity(path) == before:
        stored = (text, copy.deepcopy(data))
        with _lock:
            _cache[before] = stored
            _cache.move_to_end(before)
            while len(_cache) > MAX_ENTRIES:
                _cache.popitem(last=False)
    return text, data


def clear() -> None:
    """Drop all cached entries (test isolation)."""
    with _lock:
        _cache.clear()
