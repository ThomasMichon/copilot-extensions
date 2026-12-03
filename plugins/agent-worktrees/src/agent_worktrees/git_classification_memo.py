"""Process-local memo for branch-level worktree classification.

After its dirty check, ``git_ops._classify_git_state`` spawns up to seven
branch-level probes (``rev-list``, ``merge-base``, ``log``, ``reflog``,
``cherry`` and the tree comparison). Their answer depends only on the branch
and upstream commits, the branch reflog and repository-wide history rewrites,
so a long-lived caller such as the resident status monitor used to respawn
identical probes for every idle worktree on every refresh.

The memo key is read from files alone -- loose refs, ``packed-refs`` and the
reflog's stat -- so a hit spawns no Git process. Anything this reader cannot
model with certainty (symbolic or ambiguous names, reftable storage, replace
refs, grafts or inherited selectors such as ``GIT_DIR`` that redirect
repository/history storage) yields no key, which only means the result is not
memoized. Inherited config injection (``GIT_CONFIG_*``) is ambient like global
config and is part of the key, so a changed injection is never reused.
Only settled states are stored; ``ORPHAN`` and ``UNKNOWN`` are always
recomputed, and the caller stores nothing when any probe failed.
"""

from __future__ import annotations

import collections
import dataclasses
import os
import threading
from pathlib import Path
from typing import Any

from .git_repository_environment import _REPOSITORY_CONTEXT_ENV
from .git_state_types import WorktreeState, WorktreeStateInfo

#: Bounded LRU size; one entry per (worktree, branch, upstream, dirty) shape.
MAX_ENTRIES = 256

Key = tuple[Any, ...]

_MEMOIZABLE = frozenset({
    WorktreeState.COMPLETED, WorktreeState.UNUSED, WorktreeState.WIP, WorktreeState.DIRTY,
})
#: Git's revision-name DWIM order (``ref_rev_parse_rules``).
_RULES = (
    "{}", "refs/{}", "refs/tags/{}", "refs/heads/{}", "refs/remotes/{}", "refs/remotes/{}/HEAD",
)
_PER_WORKTREE = ("refs/bisect/", "refs/worktree/", "refs/rewritten/")
_UNSAFE = ("@{", "..", "^", "~", ":", "?", "*", "[", "\\", " ", "\t")
_CONFIG_ENV = frozenset({"GIT_CONFIG", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS"})

_lock = threading.Lock()
_entries: collections.OrderedDict[Key, WorktreeStateInfo] = collections.OrderedDict()


def key(path: Path, branch: str, upstream: str, dirty: bool) -> Key | None:
    """File-only fingerprint of every input the branch-level probes read."""
    inherited = _inherited_config()
    if inherited is None:
        return None
    dirs = _git_dirs(path)
    if dirs is None:
        return None
    git_dir, common = dirs
    if any((common / name).exists() for name in ("reftable", "info/grafts", "refs/replace")):
        return None
    packed = _packed_refs(common)
    if packed is None or any(name.startswith("refs/replace/") for name in packed):
        return None
    branch_ref = _resolve(branch, git_dir, common, packed)
    upstream_ref = _resolve(upstream, git_dir, common, packed)
    if branch_ref is None or upstream_ref is None:
        return None
    return (
        str(path), branch, upstream, dirty, branch_ref, upstream_ref,
        _stamp(common / "logs" / branch_ref[0]), _stamp(common / "shallow"), inherited,
    )


def lookup(memo_key: Key | None, **current: Any) -> WorktreeStateInfo | None:
    """Return a copy of the memoized result with *current* fields applied."""
    if memo_key is None:
        return None
    with _lock:
        cached = _entries.get(memo_key)
        if cached is None:
            return None
        _entries.move_to_end(memo_key)
    return dataclasses.replace(cached, **current)


def store(memo_key: Key | None, info: WorktreeStateInfo) -> None:
    """Memoize a settled result whose inputs did not move while it was computed."""
    if memo_key is None or info.state not in _MEMOIZABLE:
        return
    if key(Path(memo_key[0]), memo_key[1], memo_key[2], memo_key[3]) != memo_key:
        return
    with _lock:
        _entries[memo_key] = dataclasses.replace(info)
        _entries.move_to_end(memo_key)
        while len(_entries) > MAX_ENTRIES:
            _entries.popitem(last=False)


def clear() -> None:
    with _lock:
        _entries.clear()


def _inherited_config() -> tuple[tuple[str, str], ...] | None:
    """Inherited config injection, or ``None`` when probes would inherit a
    storage selector (``GIT_DIR``, ``GIT_SHALLOW_FILE``, ...) this reader ignores."""
    config: list[tuple[str, str]] = []
    for name, value in os.environ.items():
        upper = name.upper()
        if upper in _CONFIG_ENV or upper.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")):
            config.append((upper, value))
        elif upper in _REPOSITORY_CONTEXT_ENV:
            return None
    return tuple(sorted(config))


def _git_dirs(path: Path) -> tuple[Path, Path] | None:
    dot_git = path / ".git"
    try:
        if dot_git.is_dir():
            git_dir = dot_git
        else:
            pointer = dot_git.read_text(encoding="utf-8").strip()
            if not pointer.startswith("gitdir:"):
                return None
            git_dir = Path(pointer[len("gitdir:"):].strip())
            if not git_dir.is_absolute():
                git_dir = path / git_dir
        try:
            shared = (git_dir / "commondir").read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            shared = ""
    except (OSError, UnicodeDecodeError):
        return None
    common = git_dir
    if shared:
        common = Path(shared) if Path(shared).is_absolute() else git_dir / shared
    return git_dir, common


def _packed_refs(common: Path) -> dict[str, str] | None:
    try:
        text = (common / "packed-refs").read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError):
        return None
    refs: dict[str, str] = {}
    for line in text.splitlines():
        oid, _, name = line.partition(" ")
        if _is_object_id(oid) and name.strip():
            refs[name.strip()] = oid
    return refs


def _resolve(
    name: str, git_dir: Path, common: Path, packed: dict[str, str],
) -> tuple[str, str] | None:
    """``(refname, oid)`` for an unambiguous direct ref, else ``None``."""
    if not name or name.startswith("-") or _is_object_id(name) or any(
        token in name for token in _UNSAFE
    ):
        return None
    found: list[tuple[str, str]] = []
    for rule in _RULES:
        refname = rule.format(name)
        if not refname.startswith("refs/") or refname.startswith(_PER_WORKTREE):
            # Root refs, other-worktree and per-worktree names are not modelled.
            if any((base / refname).exists() for base in (git_dir, common)) or refname in packed:
                return None
            continue
        loose = common / refname
        try:
            value = None if loose.is_dir() else loose.read_text(encoding="utf-8").strip()
        except (FileNotFoundError, NotADirectoryError):
            value = None
        except (OSError, UnicodeDecodeError):
            return None
        if value is None:
            value = packed.get(refname)
        if value is None:
            continue
        if not _is_object_id(value):
            return None
        found.append((refname, value))
    return found[0] if len(found) == 1 else None


def _stamp(target: Path) -> tuple[int, int] | None:
    try:
        stat = target.stat()
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size


def _is_object_id(value: str) -> bool:
    return len(value) in (40, 64) and all(c in "0123456789abcdef" for c in value)
