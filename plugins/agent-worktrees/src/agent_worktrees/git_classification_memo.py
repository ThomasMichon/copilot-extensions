"""Process-local memo for branch-level worktree classification.

After its dirty check, ``git_ops._classify_git_state`` spawns up to seven
branch-level probes (``rev-list``, ``merge-base``, ``log``, ``reflog``,
``cherry`` and the tree comparison). Their answer depends on the branch and
upstream commits, the branch reflog and repository-wide history rewrites, so a
long-lived caller such as the resident status monitor used to respawn
identical probes for every idle worktree on every refresh.

The memo key is read from files alone -- ``HEAD``, loose refs, ``packed-refs``,
the reflog's stat and the repository, global and XDG attribute/config files --
so a hit spawns no Git process. Inherited config injection (``GIT_CONFIG_*``)
is ambient like global config and is part of the key. Reuse is also bounded by
``MAX_AGE_SECONDS``. Anything this reader cannot model with certainty (a
``HEAD`` that is detached or not on the keyed branch, symbolic or ambiguous
names, reftable storage, replace refs, grafts or inherited selectors such as
``GIT_DIR`` that redirect repository/history storage) yields no key, which
only means the result is not memoized.

Only settled states are stored; ``ORPHAN`` and ``UNKNOWN`` are always
recomputed, and the caller stores nothing when a probe failed or when
``git cherry`` proved patch equivalence (see :func:`reusable`). ``git cherry``
patch IDs are the only probe output that attributes and diff configuration can
change (the tree comparison reads object IDs with textconv and external diff
disabled), and some attribute sources -- an ignored ``.gitattributes``,
system config, includes -- are invisible to the key. Without stored
equivalence, such a change can only turn a reused ``WIP``/``UNUSED`` answer
into a fresh ``COMPLETED`` one, so a stale hit never claims merged work that
fresh Git would deny.
"""

from __future__ import annotations

import collections
import contextlib
import contextvars
import dataclasses
import os
import subprocess
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .git_repository_environment import _REPOSITORY_CONTEXT_ENV
from .git_state_types import WorktreeState, WorktreeStateInfo

#: Bounded LRU size; one entry per (worktree, branch, upstream, dirty) shape.
MAX_ENTRIES = 256
#: Upper bound on reuse, for ambient inputs the key cannot stat.
MAX_AGE_SECONDS = 600.0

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
#: Git trims only ASCII whitespace; ref names may contain Unicode whitespace.
_WS = " \t\r\n"
_CONFIG_ENV = frozenset({
    "GIT_ATTR_NOSYSTEM", "GIT_CONFIG", "GIT_CONFIG_COUNT", "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_SYSTEM",
})

_lock = threading.Lock()
_entries: collections.OrderedDict[Key, tuple[float, WorktreeStateInfo]] = collections.OrderedDict()


@dataclasses.dataclass
class Verdict:
    """Whether every probe behind a classification produced reusable output."""

    reusable: bool = True


_VERDICT: contextvars.ContextVar[Verdict | None] = contextvars.ContextVar(
    "classification_reuse_verdict", default=None,
)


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
    settings = _settings(git_dir, common)
    if settings is None:
        return None
    packed = _packed_refs(common)
    if packed is None or any(name.startswith("refs/replace/") for name in packed):
        return None
    branch_ref = _resolve(branch, git_dir, common, packed)
    upstream_ref = _resolve(upstream, git_dir, common, packed)
    if branch_ref is None or upstream_ref is None or _head(git_dir) != branch_ref[0]:
        return None
    return (
        str(path), branch, upstream, dirty, branch_ref, upstream_ref,
        _stamp(common / "logs" / branch_ref[0]), _stamp(common / "shallow"),
        inherited, settings,
    )


def lookup(memo_key: Key | None, **current: Any) -> WorktreeStateInfo | None:
    """Return a copy of the memoized result with *current* fields applied."""
    if memo_key is None:
        return None
    with _lock:
        entry = _entries.get(memo_key)
        if entry is None:
            return None
        if time.monotonic() - entry[0] >= MAX_AGE_SECONDS:
            del _entries[memo_key]
            return None
        _entries.move_to_end(memo_key)
    return dataclasses.replace(entry[1], **current)


def store(memo_key: Key | None, info: WorktreeStateInfo, *, reusable: bool = True) -> None:
    """Memoize a settled result whose inputs did not move while it was computed.

    A result whose probes were not all :func:`reusable` is never stored, and
    marks the enclosing :func:`reuse_verdict` too.
    """
    if not reusable:
        refuse()
        return
    if memo_key is None or info.state not in _MEMOIZABLE:
        return
    if key(Path(memo_key[0]), memo_key[1], memo_key[2], memo_key[3]) != memo_key:
        return
    with _lock:
        _entries[memo_key] = (time.monotonic(), dataclasses.replace(info))
        _entries.move_to_end(memo_key)
        while len(_entries) > MAX_ENTRIES:
            _entries.popitem(last=False)


def reusable(args: tuple[str, ...], probe: subprocess.CompletedProcess[str]) -> bool:
    """Whether a branch-level probe's answer may be memoized.

    Failed probes are never reused. A ``git cherry`` that found no unmerged
    (``+``) patch decides ``COMPLETED`` by patch ID, which depends on
    attributes the key cannot fully observe, so it is always recomputed.
    """
    if probe.returncode != 0:
        return False
    return args[0] != "cherry" or any(line.startswith("+") for line in probe.stdout.splitlines())


@contextlib.contextmanager
def reuse_verdict() -> Iterator[Verdict]:
    """Collect, for an outer memo, whether the enclosed classification is reusable.

    The verdict turns ``False`` when the dirty check failed or a branch-level
    probe produced output :func:`reusable` refuses, so callers apply the same
    eligibility as :func:`store` even when this memo had no key.
    """
    verdict = Verdict()
    token = _VERDICT.set(verdict)
    try:
        yield verdict
    finally:
        _VERDICT.reset(token)


def refuse() -> None:
    """Mark the enclosing :func:`reuse_verdict`, if any, as not reusable."""
    verdict = _VERDICT.get()
    if verdict is not None:
        verdict.reusable = False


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
        elif upper in _REPOSITORY_CONTEXT_ENV or upper == "GIT_ATTR_SOURCE":
            return None
    return tuple(sorted(config))


def _settings(git_dir: Path, common: Path) -> tuple[Any, ...] | None:
    """Stamps of the attribute and config files that can change patch IDs."""
    try:
        home = Path.home()
    except RuntimeError:
        return None
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "git"
    files = (
        common / "info" / "attributes", common / "config", git_dir / "config.worktree",
        xdg / "attributes", xdg / "config",
        Path(os.environ.get("GIT_CONFIG_GLOBAL") or home / ".gitconfig"),
    )
    return tuple((str(target), _stamp(target)) for target in files)


def _head(git_dir: Path) -> str | None:
    """The branch ``HEAD`` symbolically names, or ``None`` when detached/unreadable."""
    try:
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip(_WS)
    except (OSError, UnicodeDecodeError):
        return None
    return head[len("ref:"):].strip(_WS) if head.startswith("ref:") else None


def _git_dirs(path: Path) -> tuple[Path, Path] | None:
    dot_git = path / ".git"
    try:
        if dot_git.is_dir():
            git_dir = dot_git
        else:
            pointer = dot_git.read_text(encoding="utf-8").strip(_WS)
            if not pointer.startswith("gitdir:"):
                return None
            git_dir = Path(pointer[len("gitdir:"):].strip(_WS))
            if not git_dir.is_absolute():
                git_dir = path / git_dir
        try:
            shared = (git_dir / "commondir").read_text(encoding="utf-8").strip(_WS)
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
    for line in text.split("\n"):
        oid, _, name = line.partition(" ")
        if _is_object_id(oid) and name:
            refs[name] = oid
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
            value = None if loose.is_dir() else loose.read_text(encoding="utf-8").strip(_WS)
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
