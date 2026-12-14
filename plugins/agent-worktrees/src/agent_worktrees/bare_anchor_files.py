"""Keep a bare anchor's materialized files in step with its branch ref.

A worktree-class anchor is often a former ordinary clone converted to
``core.bare=true``: it keeps its index and checked-out files beside the git
dir while every real edit happens in linked worktrees. Moving only the branch
ref (:func:`bare_anchor_sync.sync_bare_anchor`) leaves those files stale. This
module checks, before the ref moves, that the files can be advanced safely,
then performs the same two-tree ``read-tree -m -u`` a checkout would run
after the ref has moved. Linked worktrees are never touched: every command
targets the anchor's own git dir, index, and work tree explicitly.

Split out of ``bare_anchor_sync.py`` to keep each module within its size cap.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from agent_procutil import no_window_flags
from plugin_resolve.git import resolve_git

from . import git_ops
from .git_repository_environment import (
    _NO_HOOKS_PATH,
    credential_config_scoped,
    repository_identity_env,
)

REFRESHED = "refreshed"
NONE = "none"
CURRENT = "current"
STALE_INDEX = "stale-index"
DIRTY = "dirty"
COLLISION = "collision"
INDEX_LOCKED = "index-locked"
REFRESH_FAILED = "refresh-failed"

#: Statuses that need no operator attention; anything else is a warning.
QUIET_STATUSES = frozenset({REFRESHED, NONE, CURRENT})

#: Bounded first-parent/history depth searched when recovering a clean index
#: left behind by an earlier ref-only sync.
_ANCESTOR_SEARCH_LIMIT = 500
_USE_CTIME = os.name != "nt"


def _git(path: str, *args: str, no_hooks: bool = False) -> subprocess.CompletedProcess[str]:
    """Run git in the anchor, ignoring inherited repository selectors.

    An ambient ``GIT_DIR``/``GIT_WORK_TREE``/``GIT_INDEX_FILE`` (for example
    from a hook or a parent git process) would otherwise redirect these
    probes and the ``read-tree -u`` refresh to an unrelated repository.
    """
    return git_ops.git(*args, cwd=path, check=False, isolated_repository=True, no_hooks=no_hooks)


def _git_dir(path: str) -> Path | None:
    out = _git(path, "rev-parse", "--absolute-git-dir")
    text = out.stdout.strip()
    return Path(text) if out.returncode == 0 and text else None


def _work(
    path: str, git_dir: Path, *args: str, no_hooks: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run git against the anchor's own index and work tree.

    ``core.bare=false`` plus an explicit ``--git-dir``/``--work-tree`` lets
    index/work-tree commands run on a bare anchor, while
    ``--no-optional-locks`` keeps the read-only checks from opportunistically
    rewriting the index.
    """
    return _git(
        path, "--no-optional-locks", "-c", "core.bare=false",
        "--git-dir", str(git_dir), "--work-tree", path, *args, no_hooks=no_hooks,
    )


def _work_with_index(
    path: str, git_dir: Path, index_file: Path, *args: str, no_hooks: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run git against a disposable copy of the anchor's index so precheck
    probes never mutate ``.git/index`` or its recovery timestamp."""
    env = repository_identity_env(preserve_credentials=credential_config_scoped())
    env["GIT_INDEX_FILE"] = str(index_file)
    env["GIT_TERMINAL_PROMPT"] = "0"
    prefix = ["-c", f"core.hooksPath={_NO_HOOKS_PATH}"] if no_hooks else []
    cmd = [
        resolve_git(env=env, cwd=path), *prefix,
        "-c", "core.bare=false", "--git-dir", str(git_dir), "--work-tree", path, *args,
    ]
    return subprocess.run(
        cmd, cwd=path, env=env, capture_output=True, text=True, check=False,
        encoding="utf-8", errors="replace", creationflags=no_window_flags(),
    )


def _tail(result: subprocess.CompletedProcess[str]) -> str:
    raw = result.stderr or result.stdout or ""
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    text = lines[-1] if lines else f"exit {result.returncode}"
    return text.replace(";", ",")[:120]


def current_status(path: str, head: str, *, no_hooks: bool = False) -> str:
    """Status for an anchor whose ref did not move: is its index at ``head``?"""
    git_dir = _git_dir(path)
    if git_dir is None or not (git_dir / "index").is_file():
        return NONE
    if _work(
        path, git_dir, "diff-index", "--cached", "--quiet", head, no_hooks=no_hooks,
    ).returncode != 0:
        return STALE_INDEX
    return CURRENT


def _plumbing_reflog_chain(
    git_dir: Path, branch: str, head: str,
) -> list[tuple[str, int, bool]] | None:
    """Return ``[(ancestor, cutoff_ns, strict), ...]`` from an unbroken trailing
    chain of plumbing ``update-ref`` entries (empty reflog message) ending at
    ``head``.

    Each entry's cutoff is tied to the exact reflog step that moved the branch
    *past* that ancestor: for the newest entry, the reflog file's nanosecond
    mtime is exact (``strict=False``, ``<= cutoff_ns``); for earlier entries
    only whole-second reflog timestamps survive, so ``strict=True`` requires
    ``< entry_ts * 10**9`` to refuse same-second ambiguity.
    """
    log_path = git_dir / "logs" / "refs" / "heads" / branch
    try:
        st = log_path.lstat()
        if not os.path.isfile(log_path) or log_path.is_symlink():
            return None
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    expected = head
    entries: list[tuple[str, int, bool]] = []
    zero = "0" * 40
    for idx, raw in enumerate(reversed(lines)):
        if len(entries) >= _ANCESTOR_SEARCH_LIMIT:
            break
        header, sep, message = raw.partition("\t")
        if sep and message.strip():
            break
        parts = header.split()
        if len(parts) < 4 or parts[1] != expected or parts[0] == zero:
            break
        try:
            entry_ts = int(parts[-2])
        except ValueError:
            break
        if idx == 0 and st.st_mtime_ns // 1_000_000_000 == entry_ts:
            cutoff_ns, strict = st.st_mtime_ns, False
        else:
            cutoff_ns, strict = entry_ts * 1_000_000_000, True
        entries.append((parts[0], cutoff_ns, strict))
        expected = parts[0]
    return entries or None


def _within_cutoff(ts_ns: int, cutoff_ns: int, strict: bool) -> bool:
    return ts_ns < cutoff_ns if strict else ts_ns <= cutoff_ns


def _files_predate_advance(
    path: str, candidate: str, head: str, cutoff_ns: int, strict: bool,
    index_stamp_ns: int | None, *, no_hooks: bool = False,
) -> bool:
    """True when neither the index nor any file differing between ``candidate``
    and ``head`` was rewritten or mode-changed after the ref-only advance past
    ``candidate``."""
    if index_stamp_ns is None or not _within_cutoff(index_stamp_ns, cutoff_ns, strict):
        return False
    diff = _git(
        path, "diff-tree", "-r", "-z", "--name-only", "--no-renames",
        "--diff-filter=MDT", candidate, head, no_hooks=no_hooks,
    )
    if diff.returncode != 0:
        return False
    for rel in filter(None, diff.stdout.split("\0")):
        local = os.path.join(path, *rel.split("/"))
        try:
            st = os.lstat(local)
        except OSError:
            return False
        # On POSIX, chmod updates ctime without changing mtime; check both.
        file_ns = max(st.st_mtime_ns, st.st_ctime_ns) if _USE_CTIME else st.st_mtime_ns
        if not _within_cutoff(file_ns, cutoff_ns, strict):
            return False
    return True


def _ancestor_trees(path: str, head: str, *, no_hooks: bool = False) -> dict[str, str]:
    """Map recent ancestor commit SHAs of ``head`` to their tree SHAs in one
    batched git call."""
    out = _git(
        path, "log", f"--max-count={_ANCESTOR_SEARCH_LIMIT + 1}", "--format=%H %T", head,
        no_hooks=no_hooks,
    )
    if out.returncode != 0:
        return {}
    trees: dict[str, str] = {}
    for line in out.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2:
            trees[parts[0]] = parts[1]
    return trees


def _match_index_base(
    path: str, git_dir: Path, head: str, *, branch: str | None = None, no_hooks: bool = False,
) -> tuple[str, int | None, bool, int | None] | None:
    """Return ``(commit, cutoff_ns, strict, index_stamp_ns)`` or ``None``.

    ``cutoff_ns`` is ``None`` on the fast path (index already at ``head``).
    Otherwise ``index_stamp_ns`` is captured before any ``update-index`` probe
    runs, and candidate trees are matched in one batched ``git log`` call.
    """
    if _work(
        path, git_dir, "diff-index", "--cached", "--quiet", head, no_hooks=no_hooks,
    ).returncode == 0:
        return (head, None, False, None)
    if not branch:
        return None
    candidates = _plumbing_reflog_chain(git_dir, branch, head)
    if candidates is None:
        return None
    try:
        idx_st = (git_dir / "index").lstat()
        index_stamp_ns = (
            max(idx_st.st_mtime_ns, idx_st.st_ctime_ns) if _USE_CTIME else idx_st.st_mtime_ns
        )
    except OSError:
        index_stamp_ns = None
    unmerged = _work(path, git_dir, "ls-files", "--unmerged", no_hooks=no_hooks)
    if unmerged.returncode != 0 or unmerged.stdout.strip():
        return None
    with tempfile.TemporaryDirectory(prefix="aw-bare-tree-") as tmp_dir:
        tmp_index = Path(tmp_dir) / "index"
        shutil.copy2(git_dir / "index", tmp_index)
        tree_out = _work_with_index(path, git_dir, tmp_index, "write-tree", no_hooks=no_hooks)
    index_tree = tree_out.stdout.strip()
    if tree_out.returncode != 0 or not index_tree:
        return None
    trees = _ancestor_trees(path, head, no_hooks=no_hooks)
    for candidate, cutoff_ns, strict in candidates:
        if trees.get(candidate) != index_tree:
            continue
        if _work(
            path, git_dir, "diff-index", "--cached", "--quiet", candidate, no_hooks=no_hooks,
        ).returncode != 0:
            continue
        return (candidate, cutoff_ns, strict, index_stamp_ns)
    return None


def _resolve_index_base(
    path: str, git_dir: Path, head: str, *, branch: str | None = None, no_hooks: bool = False,
) -> str | None:
    """Return the verified commit matching the anchor's index, or ``None``."""
    matched = _match_index_base(path, git_dir, head, branch=branch, no_hooks=no_hooks)
    if matched is None:
        return None
    base, cutoff_ns, strict, index_stamp_ns = matched
    if cutoff_ns is not None and not _files_predate_advance(
        path, base, head, cutoff_ns, strict, index_stamp_ns, no_hooks=no_hooks,
    ):
        return None
    return base


def precheck(
    path: str, old: str, new: str, *, branch: str | None = None, no_hooks: bool = False,
    base_out: list[str] | None = None,
) -> str | None:
    """Return a refusal status, or ``None`` when the files can advance safely.

    Run BEFORE the ref moves; any refusal leaves the ref where it is. A pure
    bare repo (no index) has nothing to refresh and always passes. When
    ``base_out`` is supplied and precheck succeeds on a repo with an index,
    the verified index base commit is appended to it.
    """
    git_dir = _git_dir(path)
    if git_dir is None or not (git_dir / "index").is_file():
        return None
    # Another git process owns the index; every check below would misreport.
    if (git_dir / "index.lock").exists():
        return INDEX_LOCKED
    matched = _match_index_base(path, git_dir, old, branch=branch, no_hooks=no_hooks)
    if matched is None:
        return STALE_INDEX
    base, cutoff_ns, strict, index_stamp_ns = matched
    # Probe dirty and dry-run merge against a disposable copy of the index so
    # `update-index --refresh` never rewrites `.git/index` or alters its
    # recovery timestamp if a later check (such as a collision) refuses.
    with tempfile.TemporaryDirectory(prefix="aw-bare-precheck-") as tmp_dir:
        tmp_index = Path(tmp_dir) / "index"
        shutil.copy2(git_dir / "index", tmp_index)
        _work_with_index(
            path, git_dir, tmp_index, "update-index", "-q", "--refresh", no_hooks=no_hooks,
        )
        if _work_with_index(
            path, git_dir, tmp_index, "diff-files", "--quiet", no_hooks=no_hooks,
        ).returncode != 0:
            return DIRTY
        if cutoff_ns is not None and not _files_predate_advance(
            path, base, old, cutoff_ns, strict, index_stamp_ns, no_hooks=no_hooks,
        ):
            return STALE_INDEX
        # No --exclude-per-directory: untracked paths in the way refuse here.
        if _work_with_index(
            path, git_dir, tmp_index, "read-tree", "-m", "-u", "-n", base, new, no_hooks=no_hooks,
        ).returncode != 0:
            return COLLISION
    # Current git treats IGNORED files as expendable even without
    # --exclude-per-directory, so a local path that a newly tracked one would
    # overwrite or remove is refused explicitly.
    added = _git(
        path, "diff-tree", "-r", "-z", "--name-only", "--no-renames", "--diff-filter=A", base, new,
        no_hooks=no_hooks,
    )
    if added.returncode != 0:
        return COLLISION
    tracked = _OldTracked(path, git_dir, base, no_hooks=no_hooks)
    for rel in filter(None, added.stdout.split("\0")):
        if _in_the_way(path, rel, tracked):
            return COLLISION
    if base_out is not None:
        base_out.append(base)
    return None


class _OldTracked:
    """Membership in ``old``'s tree, loaded on first use and case-folded when
    the anchor's file system is case-insensitive (``core.ignorecase``)."""

    def __init__(self, path: str, git_dir: Path, old: str, *, no_hooks: bool = False) -> None:
        self._args = (path, git_dir, old)
        self._paths: set[str] | None = None
        self._fold = False
        self._no_hooks = no_hooks

    def __contains__(self, rel: str) -> bool:
        if self._paths is None:
            path, git_dir, old = self._args
            listing = _work(
                path, git_dir, "ls-tree", "-r", "-z", "--name-only", old, no_hooks=self._no_hooks,
            )
            ignorecase = _work(
                path, git_dir, "config", "--bool", "core.ignorecase", no_hooks=self._no_hooks,
            )
            self._fold = ignorecase.stdout.strip() == "true"
            names = filter(None, listing.stdout.split("\0")) if listing.returncode == 0 else ()
            self._paths = {self._key(n) for n in names}
        return self._key(rel) in self._paths

    def _key(self, rel: str) -> str:
        return rel.casefold() if self._fold else rel


def _is_dir(local: str) -> bool:
    return os.path.isdir(local) and not os.path.islink(local)


def _in_the_way(path: str, rel: str, tracked: _OldTracked) -> bool:
    """True when a local path not tracked at ``old`` blocks newly added ``rel``.

    That is an untracked file or link at ``rel`` or at one of its parents, or
    an untracked file anywhere under a directory at ``rel``. Paths tracked at
    ``old`` are fine: git replaces those itself (a file/directory type change),
    and the dirty check above already covers their local edits.
    """
    parts = rel.split("/")
    for depth in range(1, len(parts) + 1):
        local = os.path.join(path, *parts[:depth])
        if not os.path.lexists(local):
            return False
        if not _is_dir(local):
            return "/".join(parts[:depth]) not in tracked
    for dirpath, dirnames, filenames in os.walk(local):
        links = [d for d in dirnames if os.path.islink(os.path.join(dirpath, d))]
        for name in (*filenames, *links):
            sub = os.path.relpath(os.path.join(dirpath, name), path).replace(os.sep, "/")
            if sub not in tracked:
                return True
    return False


def refresh(
    path: str, old: str, new: str, *, branch: str | None = None, no_hooks: bool = False,
) -> str:
    """Advance the anchor's index and files from ``old`` (or its verified
    ref-only-sync ancestor matching the current index) to ``new``."""
    git_dir = _git_dir(path)
    if git_dir is None or not (git_dir / "index").is_file():
        return NONE
    base = _resolve_index_base(path, git_dir, old, branch=branch, no_hooks=no_hooks)
    if base is None:
        return f"{REFRESH_FAILED}:index does not match expected ancestor"
    # Re-stat the real index now that precheck has passed: precheck probed a
    # disposable index copy so stat-only drift was left untouched there.
    _git(
        path, "-c", "core.bare=false", "--git-dir", str(git_dir), "--work-tree", path,
        "update-index", "-q", "--refresh", no_hooks=no_hooks,
    )
    result = _work(path, git_dir, "read-tree", "-m", "-u", base, new, no_hooks=no_hooks)
    if result.returncode != 0:
        return f"{REFRESH_FAILED}:{_tail(result)}"
    return REFRESHED


def status_of(detail: str) -> str | None:
    """Extract the ``files=<status>`` token from a sync result detail.

    The token follows the first ``; files=`` so a failure tail can never be
    mistaken for it.
    """
    marker = "; files="
    idx = detail.find(marker)
    if idx < 0:
        return None
    return detail[idx + len(marker):].split(";", 1)[0].split(":", 1)[0].strip()
