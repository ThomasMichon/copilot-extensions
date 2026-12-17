"""Expendable Git-ignored content during whole-checkout disposal.

Everything matched by ``.gitignore`` (and repository exclude rules) inside a
managed worktree checkout -- test virtual environments (``.test-venvs``),
test run outputs (``.test-runs``, ``tools/.test-runs``), build outputs,
caches, and similar disposable artifacts -- is treated as expendable during
``finalize``, ``cleanup``, and ``dehydrate``.

Explicitly preserved homes such as ``.effort-agenda`` remain protected by
:mod:`checkout_data` whether or not Git ignores them, tracked files (including
force-added files inside ignored directories) are never removed here, and
non-ignored untracked files continue to be protected by each disposal's normal
clean-tree checks.

Pre-removing expendable ignored paths while the checkout's Git root is still
intact (:func:`predelete_blocker`) uses Windows ``\\\\?\\`` long paths and
clears read-only attributes so deep virtual environments and test trees do not
cause ``git worktree remove`` to fail partway or leave a checkout without its
Git metadata.
"""

from __future__ import annotations

import os
import shutil
import stat
import time
from collections.abc import Callable
from pathlib import Path, PurePosixPath, PureWindowsPath

from . import checkout_data, git_ops

TEST_VENV_ROOT_NAMES = (".test-venvs", ".test-runs")
_PRESERVED_ROOT_NAMES = frozenset({".effort-agenda"})

_GROUP_FILES = frozenset({".gitignore", "cachedir.tag", ".lock", "scratch-owner.json"})
_ENV_DIRS = frozenset({"bin", "scripts", "lib", "lib64", "include", "share", ".bootstrap-uv-cache"})
_ENV_FILES = frozenset({
    "pyvenv.cfg", "python", "python.exe", ".gitignore", ".typecheck-prepared", ".lock",
    ".dep-fingerprint", "cachedir.tag", ".preparation-generation",
})
_EVIDENCE_NAMES = frozenset({"reports", "evidence", "captures", "artifacts", "logs", "test-results"})
_MAX_GROUP_DEPTH = 3
_GIT_TIMEOUT_SECS = 30.0
_LS_FILES_BATCH_CHARS = 8192
_WIN_RETRY_ERRNOS = frozenset({5, 32, 145})  # ACCESS_DENIED, SHARING_VIOLATION, DIR_NOT_EMPTY
_WIN_RETRY_WINDOW_SECS = 1.5
MAX_INSPECTED_ENTRIES = 500_000
MAX_INSPECTION_SECS = 30.0


class InspectionBudgetExceeded(Exception):
    """A test-root inspection exceeded its entry or time bound."""


class _Budget:
    def __init__(self) -> None:
        self.left = MAX_INSPECTED_ENTRIES
        self.deadline = time.monotonic() + MAX_INSPECTION_SECS

    def check(self) -> None:
        if time.monotonic() > self.deadline:
            raise InspectionBudgetExceeded

    def take(self) -> None:
        self.left -= 1
        if self.left < 0:
            raise InspectionBudgetExceeded
        self.check()


def native_path(path: str | Path) -> str:
    """Use the Win32 long-path form so deep environments remain removable."""
    text = os.path.abspath(str(path))
    if os.name != "nt" or text.startswith("\\\\?\\"):
        return text
    if text.startswith("\\\\"):
        return "\\\\?\\UNC\\" + text[2:]
    return "\\\\?\\" + text


def _is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_reparse_tag", 0)) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def _lstat(path: str | Path) -> os.stat_result | None:
    try:
        return os.lstat(native_path(path))
    except OSError:
        return None


def _is_real_dir(path: str | Path) -> bool:
    info = _lstat(path)
    return info is not None and not _is_link(info) and stat.S_ISDIR(info.st_mode)


def _has_marker(path: Path) -> bool:
    marker = _lstat(path / "pyvenv.cfg")
    return marker is not None and not _is_link(marker) and stat.S_ISREG(marker.st_mode)


def _scan(path: str, budget: _Budget) -> list[os.DirEntry[str]]:
    budget.take()
    listed: list[os.DirEntry[str]] = []
    with os.scandir(native_path(path)) as entries:
        for entry in entries:
            budget.take()  # charged as enumerated, so a wide directory stops early
            listed.append(entry)
    return listed


def _valid_layout(path: Path, budget: _Budget) -> bool:
    """The whole environment has the standard layout and no evidence."""
    pending: list[str] = []
    try:
        for entry in _scan(str(path), budget):
            info = entry.stat(follow_symlinks=False)
            budget.check()
            name = entry.name.lower()
            if name in _ENV_DIRS:
                if _is_link(info):
                    continue  # never traversed; removal unlinks it
                if not stat.S_ISDIR(info.st_mode):
                    return False
                pending.append(entry.path)
            elif name not in _ENV_FILES or not (_is_link(info) or stat.S_ISREG(info.st_mode)):
                return False
        while pending:
            for entry in _scan(pending.pop(), budget):
                info = entry.stat(follow_symlinks=False)
                budget.check()
                if _is_link(info):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    if entry.name.lower() in _EVIDENCE_NAMES:
                        return False
                    pending.append(entry.path)
                elif not stat.S_ISREG(info.st_mode):
                    return False
    except OSError:
        return False
    budget.check()
    return True


def _collect(path: Path, depth: int, venvs: list[Path], budget: _Budget) -> bool:
    try:
        listed = _scan(str(path), budget)
    except OSError:
        return False
    for entry in sorted(listed, key=lambda item: item.name):
        child = path / entry.name
        info = _lstat(child)
        budget.check()
        if info is None or _is_link(info):
            return False
        if stat.S_ISREG(info.st_mode):
            if entry.name.lower() not in _GROUP_FILES:
                return False
            continue
        if not stat.S_ISDIR(info.st_mode) or entry.name.lower() in _EVIDENCE_NAMES:
            return False
        marked = _has_marker(child)
        budget.check()
        if marked:
            if not _valid_layout(child, budget):
                return False
            venvs.append(child)
        elif depth >= _MAX_GROUP_DEPTH or not _collect(child, depth + 1, venvs, budget):
            return False
    budget.check()
    return True


def disposable_venvs(root: str | Path, budget: _Budget | None = None) -> list[Path] | None:
    """Return the environments in a recognized root, or None if unrecognized.

    An empty list means the root holds only group directories and runner
    metadata (for example after an interrupted removal). Raises
    :class:`InspectionBudgetExceeded` when the walk exceeds its bound.
    """
    path = Path(root)
    if path.name not in TEST_VENV_ROOT_NAMES or not _is_real_dir(path):
        return None
    venvs: list[Path] = []
    return venvs if _collect(path, 1, venvs, budget or _Budget()) else None


def recognized_roots(checkout: str | Path) -> list[Path]:
    """Recognized test-venv roots at the top of *checkout* (raises on budget)."""
    base, budget = Path(checkout), _Budget()
    found = [base / name for name in TEST_VENV_ROOT_NAMES if disposable_venvs(base / name, budget) is not None]
    budget.check()
    return found


def unrecognized_roots(checkout: str | Path) -> list[Path]:
    """Test roots at the top of *checkout* holding other content (raises on budget)."""
    base, budget = Path(checkout), _Budget()
    held = [base / name for name in TEST_VENV_ROOT_NAMES
            if _is_real_dir(base / name) and disposable_venvs(base / name, budget) is None]
    budget.check()
    return held


def data_blocker(checkout: str | Path) -> str | None:
    """Git-ignored checkout content is expendable and does not hold disposal.

    Explicitly preserved homes (such as ``.effort-agenda``) and tracked
    submodules remain guarded by :func:`checkout_data.preservation_reason`,
    and non-ignored untracked files remain guarded by each disposal's own
    clean-tree checks.
    """
    return None


def _lstat_strict(path: str | Path) -> os.stat_result | None:
    """Return lstat result, ``None`` only for ``FileNotFoundError``; re-raise other OSErrors."""
    try:
        return os.lstat(native_path(path))
    except FileNotFoundError:
        return None


def _batched_pathspecs(specs: list[str], *, max_chars: int | None = None) -> list[list[str]]:
    """Split pathspecs into command-line-safe batches for Windows process launches."""
    limit = _LS_FILES_BATCH_CHARS if max_chars is None else max_chars
    batches: list[list[str]] = []
    current: list[str] = []
    size = 0
    for spec in specs:
        cost = len(spec) + 4
        if current and size + cost > limit:
            batches.append(current)
            current = [spec]
            size = cost
        else:
            current.append(spec)
            size += cost
    if current:
        batches.append(current)
    return batches


def _safe_relative_ignored_path(base: Path, rel: str) -> tuple[str, Path] | None:
    """Validate an ignored repo-relative path and ensure no symlinked ancestor escapes *base*.

    Raises ``OSError`` on permission or I/O errors so callers fail closed
    instead of treating an unreadable path as absent.
    """
    cleaned = rel.rstrip("/")
    if not cleaned:
        return None
    relative = PurePosixPath(cleaned)
    if (
        not relative.parts or relative.is_absolute() or PureWindowsPath(cleaned).drive
        or "\\" in cleaned or any(ord(ch) < 32 for ch in cleaned)
        or any(part in {".", "..", ".git"} for part in relative.parts)
        or relative.parts[0] in _PRESERVED_ROOT_NAMES
    ):
        return None
    current = base
    for part in relative.parts[:-1]:
        current = current / part
        info = _lstat_strict(current)
        if info is None or _is_link(info) or not stat.S_ISDIR(info.st_mode):
            return None
    target = current / relative.parts[-1]
    if _lstat_strict(target) is None:
        return None
    return cleaned, target


def expendable_ignored_paths(checkout: str | Path) -> list[Path] | None:
    """Return untracked Git-ignored paths safe to pre-remove before checkout disposal.

    Uses ``git ls-files --others --ignored --exclude-standard --directory -z``
    (stopping at untracked ignored directory roots without statting the tracked
    tree, while descending past any ignored directory that contains a force-added
    tracked file so ignored siblings are still reclaimed), disables FSMonitor,
    enables Windows long paths, skips explicitly preserved homes such as
    ``.effort-agenda``, and verifies with batched ``git ls-files`` calls that
    no returned path contains a tracked file. Returns ``None`` on Git or
    filesystem inspection failure so callers fail closed.
    """
    base = Path(checkout)
    try:
        if _lstat_strict(base / ".git") is None:
            return []
    except OSError:
        return None
    try:
        listed = git_ops.git(
            "--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "core.longpaths=true",
            "--literal-pathspecs",
            "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z",
            cwd=base, check=False, timeout=_GIT_TIMEOUT_SECS, isolated_repository=True,
        )
    except Exception:
        return None
    if listed.returncode != 0:
        return None
    candidates: list[tuple[str, Path]] = []
    try:
        for entry in listed.stdout.split("\0"):
            if not entry:
                continue
            validated = _safe_relative_ignored_path(base, entry)
            if validated is not None:
                candidates.append(validated)
    except OSError:
        return None
    if not candidates:
        return []
    rel_specs = [rel for rel, _ in candidates]
    tracked_paths: list[str] = []
    for batch in _batched_pathspecs(rel_specs):
        try:
            tracked = git_ops.git(
                "--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "core.longpaths=true",
                "--literal-pathspecs",
                "ls-files", "-z", "--", *batch,
                cwd=base, check=False, timeout=_GIT_TIMEOUT_SECS, isolated_repository=True,
            )
        except Exception:
            return None
        if tracked.returncode != 0:
            return None
        tracked_paths.extend(item for item in tracked.stdout.split("\0") if item)
    safe: list[Path] = []
    safe_rels: list[str] = []
    for rel, target in sorted(candidates, key=lambda item: (len(PurePosixPath(item[0]).parts), item[0])):
        prefix = rel + "/"
        if any(tp == rel or tp.startswith(prefix) for tp in tracked_paths):
            continue
        if any(rel == kept or rel.startswith(kept + "/") for kept in safe_rels):
            continue
        safe_rels.append(rel)
        safe.append(target)
    return safe


def untracked_and_ignored(checkout: str | Path, name: str) -> bool:
    """Git tracks nothing under *name* and ignores it (fails closed)."""
    try:
        listed = git_ops.git("ls-files", "-z", "--", f"{name}/", cwd=checkout, check=False,
                             timeout=_GIT_TIMEOUT_SECS, isolated_repository=True)
        if listed.returncode != 0 or listed.stdout:
            return False
        ignored = git_ops.git("check-ignore", "-q", f"{name}/", cwd=checkout, check=False,
                              timeout=_GIT_TIMEOUT_SECS, isolated_repository=True)
    except Exception:
        return False
    return ignored.returncode == 0


def _retry_windows_transient(op: Callable[[], object], path: str) -> None:
    """Run a filesystem unlink/rmdir, clearing read-only bits and retrying Windows transient locks."""
    deadline = time.monotonic() + _WIN_RETRY_WINDOW_SECS
    delay = 0.02
    chmod_tried = False
    while True:
        try:
            op()
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            if isinstance(exc, PermissionError) and not chmod_tried:
                chmod_tried = True
                try:
                    os.chmod(path, stat.S_IWRITE)
                except OSError:
                    pass
                try:
                    op()
                    return
                except FileNotFoundError:
                    return
                except OSError as retry_exc:
                    exc = retry_exc
            winerr = getattr(exc, "winerror", None)
            if os.name != "nt" or winerr not in _WIN_RETRY_ERRNOS or time.monotonic() >= deadline:
                raise
            time.sleep(min(delay, max(0.0, deadline - time.monotonic())))
            delay = min(delay * 2.0, 0.15)


def _remove_file(path: str) -> None:
    _retry_windows_transient(lambda: os.unlink(path), path)


def _remove_link(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        return
    except OSError:
        _retry_windows_transient(lambda: os.rmdir(path), path)


def _remove_dir(path: str) -> None:
    _retry_windows_transient(lambda: os.rmdir(path), path)


def _purge(path: str, keep: str | None) -> None:
    """Empty *path* bottom-up without following links."""
    try:
        with os.scandir(path) as entries:
            listed = list(entries)
    except PermissionError:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        with os.scandir(path) as entries:
            listed = list(entries)
    for entry in listed:
        info = entry.stat(follow_symlinks=False)
        if _is_link(info):
            _remove_link(entry.path)
        elif stat.S_ISDIR(info.st_mode):
            _purge(entry.path, None)
            _remove_dir(entry.path)
        elif keep is None or entry.name != keep:
            _remove_file(entry.path)


def remove_tree(path: str | Path) -> None:
    """Remove *path*: clears read-only bits, uses long paths, never follows links.

    A venv keeps its ``pyvenv.cfg`` until last so an interrupted removal
    stays recognizable on the next attempt. Raises ``OSError`` on failure.
    """
    native = native_path(path)
    try:
        info = os.lstat(native)
    except FileNotFoundError:
        return
    if _is_link(info):
        _remove_link(native)
        return
    if not stat.S_ISDIR(info.st_mode):
        _remove_file(native)
        return
    _purge(native, "pyvenv.cfg")
    marker = os.path.join(native, "pyvenv.cfg")
    if os.path.lexists(marker):
        _remove_file(marker)
    _remove_dir(native)


def predelete_blocker(checkout: str | Path) -> str | None:
    """Remove expendable untracked Git-ignored paths while the checkout's Git root is intact.

    Call only inside a whole-checkout disposal, after its data and process
    gates and immediately before ``git worktree remove``. Explicitly preserved
    homes (``.effort-agenda``), tracked files, and non-ignored untracked files
    are never removed here. Returns a blocker when Git inspection fails or an
    expendable path cannot be removed (for example, a process still holds an
    open handle); the caller then defers disposal with the Git root intact.
    """
    if preserved := checkout_data.preservation_hint(checkout):
        return preserved
    paths = expendable_ignored_paths(checkout)
    if paths is None:
        return (
            f"cannot enumerate Git-ignored paths in {checkout}; "
            "disposal deferred with the Git root intact"
        )
    for target in paths:
        try:
            remove_tree(target)
        except OSError as exc:
            return (
                f"expendable ignored path {target} could not be removed ({exc.__class__.__name__}); "
                "a process may still use it. Disposal deferred with the Git root intact"
            )
    return None


def remove_checkout_remainder(anchor: str | Path, worktree_path: str | Path, *, prune: bool) -> None:
    """Finish removing a worktree directory after ``git worktree remove`` ran.

    Assumes ``preservation_reason()`` already cleared before removal started;
    checks ``preservation_hint()`` (``.effort-agenda``) on every attempt so a
    partial ``git worktree remove`` that already deleted ``.git`` is never
    permanently trapped as a missing-Git-root directory.
    """
    wt_dir = Path(worktree_path)
    if not wt_dir.exists():
        return
    if reason := checkout_data.preservation_hint(wt_dir):
        raise ValueError(reason)
    for attempt in range(4):
        if reason := checkout_data.preservation_hint(wt_dir):
            raise ValueError(reason)
        try:
            remove_tree(wt_dir)
        except OSError:
            pass
        if not wt_dir.exists():
            break
        time.sleep(0.25 * (attempt + 1))
    if wt_dir.exists():
        raise ValueError(f"Could not remove worktree directory: {wt_dir}")
    if prune:
        git_ops.git("-c", "core.fsmonitor=false", "worktree", "prune", cwd=anchor, check=False)


def clear_readonly_and_retry(func: Callable[[str], object], path: str, _exc: object) -> None:
    """``shutil.rmtree`` error handler: clear read-only bits and retry Windows transient locks."""
    try:
        _retry_windows_transient(lambda: func(path) and None, path)
    except OSError:
        pass


def rmtree_best_effort(path: str | Path) -> None:
    """``shutil.rmtree(ignore_errors=True)`` that also clears read-only bits
    and uses the long-path form on Windows."""
    try:
        shutil.rmtree(native_path(path), onerror=clear_readonly_and_retry)
    except OSError:
        pass


__all__ = [
    "MAX_INSPECTED_ENTRIES", "MAX_INSPECTION_SECS", "TEST_VENV_ROOT_NAMES", "InspectionBudgetExceeded",
    "clear_readonly_and_retry", "data_blocker", "disposable_venvs", "expendable_ignored_paths",
    "native_path", "predelete_blocker", "recognized_roots", "remove_tree", "rmtree_best_effort",
    "unrecognized_roots", "untracked_and_ignored",
]
