"""Remove the copies left by the retired static instruction publisher.

Earlier releases copied plugin instruction templates into one Git-ignored
checkout namespace and added a single rule for it to ``info/exclude``. Plugins
now deliver that policy as plugin rules, so this module only cleans up what the
retired publisher left behind. It removes untracked regular files inside the
namespace, prunes the directories it empties and removes the exact exclude rule
once no worktree of the repository still has the namespace. Tracked files,
the contents of submodules and other nested repositories, links and
everything outside the namespace are left untouched. Just before each delete,
cleanup checks again that every parent directory is still a plain directory
inside the namespace. Cleanup is best-effort: it reports problems in its result
and never raises them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import stat
import subprocess
import time
import unicodedata

NAMESPACE = ".github/instructions/agent-worktrees-generated"
CONTEXT_LOCALS_NAMESPACE = ".github/copilot/context-locals"
INSTRUCTIONS_NAMESPACE = ".github/instructions"
LOCAL_INSTRUCTION_SUFFIX = ".local.instructions.md"
EXCLUDE_RULE = f"/{NAMESPACE}/"
_MAX_EXCLUDE_BYTES = 2 * 1024 * 1024
_MAX_POINTER_BYTES = 4096
_REPARSE_POINT = 0x400
_GIT_CEILING_S = 15.0
_EVIDENCE_ATTEMPTS = 3
_PATHSPEC_ENV = {
    "GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS",
    "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS",
}
_METADATA_DIRECTORY = "agent-worktrees-local-guidance"
_RETIRED_METADATA = ("owners.json", "publication.json", "pair-pending")


@dataclass
class CleanupResult:
    """Outcome of one cleanup.

    ``failures`` lists operations that went wrong. ``skipped`` lists what
    cleanup left alone on purpose because changing it could reach data that is
    not a retired copy. Callers report both as warnings.
    """

    removed: int = 0
    exclude_removed: bool = False
    failures: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)


class _UnsafeExclude(Exception):
    """The shared exclude file would be reached through a link."""


def _remaining(deadline: float | None, ceiling: float | None = None) -> float | None:
    if deadline is None:
        return ceiling
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("retired instruction cleanup budget exhausted")
    return min(remaining, ceiling) if ceiling is not None else remaining


def _lstat(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)


def _folded(relative: str) -> str:
    return unicodedata.normalize("NFC", relative).casefold()


def _relative(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def _protected(relative: str, tracked: set[str]) -> bool:
    """Return whether Git tracks *relative* or one of its parent directories.

    The index lists a submodule only as one gitlink entry for its directory, so
    the files inside a submodule are protected through that parent entry.
    """
    parts = _folded(relative).split("/")
    return any("/".join(parts[:end]) in tracked for end in range(len(parts), 0, -1))


def _nested_repository(directory: Path) -> bool:
    """Return whether *directory* has a ``.git`` file or directory.

    An entry that cannot be inspected counts as a repository, so cleanup never
    guesses that a directory is safe to change.
    """
    try:
        (directory / ".git").lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _nested_at_or_above(directory: Path, root: Path) -> bool:
    """Return whether *directory* or a parent below *root* is a nested repository."""
    for current in (directory, *directory.parents):
        if current == root:
            return False
        if _nested_repository(current):
            return True
    return False


def _redirection(
    path: Path, root: Path, anchor: str, *, namespace: str = NAMESPACE,
) -> str | None:
    """Explain why changing *path* could reach outside the namespace, or return None.

    A directory can be replaced by a link or junction after the walk, for
    example while Git is queried. Each directory between *root* and *path* must
    still be a plain directory, and *path* must still resolve inside *anchor*,
    the namespace's resolved location when cleanup started. The caller checks
    *path* itself first.
    """
    current = root
    for part in path.relative_to(root).parts[:-1]:
        current = current / part
        try:
            info = _lstat(current)
        except OSError:
            info = None
        if info is None or _is_link(info) or not stat.S_ISDIR(info.st_mode):
            return (
                f"left the contents of {_relative(current, root)} unchanged "
                "because it is no longer a plain directory"
            )
    try:
        resolved = os.path.normcase(os.path.realpath(path))
        inside = os.path.commonpath([resolved, anchor]) == anchor
    except (OSError, ValueError):
        inside = False
    if not inside:
        return f"left {_relative(path, root)} unchanged because it resolves outside {namespace}"
    return None


def _skip(result: CleanupResult, message: str) -> None:
    if message not in result.skipped:
        result.skipped.append(message)


def _git(root: Path, *args: str, deadline: float | None) -> bytes:
    """Run one bounded Git query.

    When a launch owner runs foreground preparation inside a process group it
    owns, Git stays in that group so cancelling the owner also stops Git. Only
    that owner can safely stop the shared group, so a timeout exits instead of
    returning to the caller.
    """
    from .git_ops import repository_identity_env
    from .push_timeout import run_bounded

    env = {
        key: value for key, value in repository_identity_env().items()
        if key.upper() not in _PATHSPEC_ENV
    }
    owned_group = (
        deadline is None and os.name != "nt"
        and os.environ.get("WORKTREE_MANAGER_ENGINE_OWNS_PROCESS_GROUP") == "1"
    )
    try:
        result = run_bounded(
            ["git", "-C", str(root), *args], cwd=None, binary=True,
            timeout=_remaining(deadline, _GIT_CEILING_S), env=env,
            inherit_process_group=owned_group,
        )
    except subprocess.TimeoutExpired as exc:
        if owned_group:
            raise SystemExit(
                "retired instruction cleanup: Git timed out; exiting so the "
                "process-group owner can stop the remaining processes"
            ) from exc
        raise
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"git {args[0]} failed ({result.returncode}): {detail}")
    return result.stdout


def _git_directories(root: Path) -> tuple[Path, Path] | None:
    """Resolve the checkout's Git and common directories without spawning Git."""
    marker = root / ".git"
    info = _lstat(marker)
    if info is None or _is_link(info):
        return None
    if stat.S_ISDIR(info.st_mode):
        git_dir = marker
    elif stat.S_ISREG(info.st_mode):
        with marker.open("rb") as handle:
            text = handle.read(_MAX_POINTER_BYTES).decode("utf-8").strip()
        if not text.startswith("gitdir:"):
            return None
        target = Path(text[len("gitdir:"):].strip())
        git_dir = target if target.is_absolute() else root / target
    else:
        return None
    common = git_dir
    pointer = git_dir / "commondir"
    pointer_info = _lstat(pointer)
    if pointer_info is not None and stat.S_ISREG(pointer_info.st_mode):
        with pointer.open("rb") as handle:
            value = Path(handle.read(_MAX_POINTER_BYTES).decode("utf-8").strip())
        common = value if value.is_absolute() else git_dir / value
    return Path(os.path.abspath(git_dir)), Path(os.path.abspath(common))


def _directory_state(root: Path, namespace: str) -> str:
    """Classify *namespace* below *root* as ``absent``, ``directory`` or ``linked``."""
    current = root
    for part in namespace.split("/"):
        current = current / part
        info = _lstat(current)
        if info is None:
            return "absent"
        if _is_link(info):
            return "linked"
        if not stat.S_ISDIR(info.st_mode):
            return "absent"
    return "directory"


def _namespace_state(root: Path) -> str:
    """Classify the namespace as ``absent``, ``directory`` or ``linked``."""
    return _directory_state(root, NAMESPACE)


def _tracked_under(root: Path, namespace: str, *, deadline: float | None) -> set[str]:
    # Include staged removals so an in-progress index change is never undone,
    # and match from the top-level path segment so ancestor gitlinks (such as
    # an uninitialized submodule at ``.github/copilot``) are always returned.
    top = namespace.split("/", 1)[0]
    pathspec = f":(icase){top}"
    output = (
        _git(root, "ls-files", "-z", "--", pathspec, deadline=deadline)
        + _git(
            root, "diff", "--cached", "--name-only", "--relative", "--diff-filter=D",
            "--no-renames", "-z", "--", pathspec, deadline=deadline,
        )
    )
    return {_folded(os.fsdecode(raw)) for raw in output.split(b"\0") if raw}


def _tracked(root: Path, *, deadline: float | None) -> set[str]:
    return _tracked_under(root, NAMESPACE, deadline=deadline)


def _index_signature(git_dir: Path) -> tuple[int, int, int, int] | None:
    """Identify the current index file; Git replaces it whenever it changes."""
    info = _lstat(git_dir / "index")
    if info is None:
        return None
    return info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _collect(
    directory: Path, root: Path, files: list[Path], directories: list[Path], result: CleanupResult,
    *, deadline: float | None,
) -> None:
    """List regular files and directories below *directory* without changing them.

    Links are skipped, so the walk never leaves the namespace. A directory with
    its own ``.git`` entry belongs to another repository, such as a submodule,
    so the walk records it as skipped and does not enter it. Directories are
    listed after their contents, which is the order in which they can be pruned.
    """
    try:
        with os.scandir(directory) as iterator:
            entries = list(iterator)
    except OSError as exc:
        result.failures.append(f"cannot list {_relative(directory, root)}: {exc.strerror or exc}")
        return
    for entry in entries:
        _remaining(deadline)
        path = Path(entry.path)
        try:
            info = entry.stat(follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError as exc:
            result.failures.append(f"cannot inspect {_relative(path, root)}: {exc.strerror or exc}")
            continue
        if _is_link(info):
            continue
        if stat.S_ISDIR(info.st_mode):
            if _nested_repository(path):
                result.skipped.append(
                    f"left {_relative(path, root)} unchanged because it contains a nested Git repository"
                )
                continue
            _collect(path, root, files, directories, result, deadline=deadline)
            directories.append(path)
        elif stat.S_ISREG(info.st_mode):
            files.append(path)


def _remove_untracked(
    root: Path, git_dir: Path, candidates: list[Path], result: CleanupResult,
    *, anchor: str, deadline: float | None, namespace: str = NAMESPACE,
) -> set[str] | None:
    """Delete the candidates that Git does not track; return the tracked paths.

    The candidate list is fixed before Git is asked which files it tracks, so a
    file created later is never deleted. A candidate is kept when Git tracks it
    or one of its parent directories, which covers submodule contents. If the
    index changes during the lookup or the deletions, the remaining candidates
    are checked again with a new lookup. Each lookup can only remove candidates
    from the list. Just before each delete, the candidate's path is checked
    again so a directory replaced by a link cannot redirect the delete.
    Returns None when the index did not stay still long enough.
    """
    pending = candidates
    for _attempt in range(_EVIDENCE_ATTEMPTS):
        before = _index_signature(git_dir)
        tracked = (
            _tracked(root, deadline=deadline)
            if namespace == NAMESPACE
            else _tracked_under(root, namespace, deadline=deadline)
        )
        pending = [path for path in pending if not _protected(_relative(path, root), tracked)]
        if _index_signature(git_dir) != before:
            continue
        for position, path in enumerate(pending):
            _remaining(deadline)
            if _index_signature(git_dir) != before:
                pending = pending[position:]
                break
            info = _lstat(path)
            if info is None or _is_link(info) or not stat.S_ISREG(info.st_mode):
                continue
            # A repository can appear after the walk, for example a submodule update.
            if _nested_at_or_above(path.parent, root):
                result.skipped.append(
                    f"left {_relative(path, root)} unchanged because it is inside a nested Git repository"
                )
                continue
            redirected = _redirection(path, root, anchor, namespace=namespace)
            if redirected is not None:
                _skip(result, redirected)
                continue
            try:
                path.unlink()
                result.removed += 1
            except FileNotFoundError:
                pass
            except OSError as exc:
                result.failures.append(f"cannot remove {_relative(path, root)}: {exc.strerror or exc}")
        else:
            return tracked
    result.failures.append(
        f"the Git index kept changing; left {len(pending)} retired instruction "
        "copies for a later cleanup"
    )
    return None


def _prune(
    directories: list[Path], root: Path, anchor: str, result: CleanupResult,
    *, namespace: str = NAMESPACE,
) -> int:
    removed = 0
    for directory in directories:
        info = _lstat(directory)
        if info is None or _is_link(info) or not stat.S_ISDIR(info.st_mode):
            continue
        redirected = _redirection(directory, root, anchor, namespace=namespace)
        if redirected is not None:
            _skip(result, redirected)
            continue
        try:
            directory.rmdir()
            removed += 1
        except OSError:
            pass
    return removed


def _without_rule(content: bytes) -> bytes:
    rule = EXCLUDE_RULE.encode("utf-8")
    return b"".join(
        line for line in content.splitlines(keepends=True)
        if line.rstrip(b"\r\n") != rule
    )


def _read_exclude(exclude: Path) -> bytes | None:
    info = _lstat(exclude)
    if info is None or _is_link(info) or not stat.S_ISREG(info.st_mode):
        return None
    if info.st_size > _MAX_EXCLUDE_BYTES:
        return None
    with exclude.open("rb") as handle:
        content = handle.read(_MAX_EXCLUDE_BYTES + 1)
    return None if len(content) > _MAX_EXCLUDE_BYTES else content


def _contained_exclude(common_dir: Path) -> Path | None:
    """Return the shared exclude file when it lies inside the Git directory.

    Returns None when the Git directory has no ``info`` directory. Raises
    ``_UnsafeExclude`` when ``info`` is a link or junction, or when the exclude
    path resolves outside the Git directory, so cleanup never reads or rewrites
    a file elsewhere.
    """
    directory = common_dir / "info"
    info = _lstat(directory)
    if info is None:
        return None
    if _is_link(info):
        raise _UnsafeExclude("left info/exclude unchanged because the Git info directory is a link")
    if not stat.S_ISDIR(info.st_mode):
        return None
    exclude = directory / "exclude"
    try:
        relative = exclude.resolve().relative_to(common_dir.resolve())
    except (OSError, RuntimeError, ValueError):
        relative = None
    if relative is None or tuple(_folded(part) for part in relative.parts) != ("info", "exclude"):
        raise _UnsafeExclude("left info/exclude unchanged because it resolves outside the Git directory")
    return exclude


def _other_worktree_has_namespace(root: Path, *, deadline: float | None) -> bool:
    """Keep the shared exclude rule while another worktree still has copies."""
    try:
        # NUL-separated output keeps paths verbatim; plain porcelain may quote them.
        listing = _git(root, "worktree", "list", "--porcelain", "-z", deadline=deadline)
    except (OSError, ValueError):
        return True
    own = os.path.normcase(os.path.abspath(root))
    for raw in listing.split(b"\0"):
        if not raw.startswith(b"worktree "):
            continue
        path = Path(os.fsdecode(raw[len(b"worktree "):]))
        if os.path.normcase(os.path.abspath(path)) == own:
            continue
        if _namespace_state(path) != "absent":
            return True
    return False


def _remove_exclude_rule(common_dir: Path) -> bool:
    exclude = _contained_exclude(common_dir)
    if exclude is None:
        return False
    content = _read_exclude(exclude)
    if content is None:
        return False
    updated = _without_rule(content)
    if updated == content:
        return False
    temporary = exclude.with_name(f".{exclude.name}.{os.getpid()}.cleanup")
    # Check the location again before each write in case info became a link.
    if _contained_exclude(common_dir) != exclude:
        return False
    try:
        temporary.write_bytes(updated)
        # Leave a concurrently edited file alone rather than lose that edit.
        if _contained_exclude(common_dir) != exclude or _read_exclude(exclude) != content:
            return False
        os.replace(temporary, exclude)
    finally:
        temporary.unlink(missing_ok=True)
    return True


def _list_retired_metadata(git_dir: Path) -> list[Path]:
    directory = git_dir / _METADATA_DIRECTORY
    info = _lstat(directory)
    if info is None or _is_link(info) or not stat.S_ISDIR(info.st_mode):
        return []
    found: list[Path] = []
    for name in _RETIRED_METADATA:
        path = directory / name
        entry = _lstat(path)
        if entry is not None and not _is_link(entry) and stat.S_ISREG(entry.st_mode):
            found.append(path)
    return found


def _metadata_path_safe(git_dir: Path, path: Path, anchor: str) -> bool:
    """Return whether *path* is still a regular file inside a plain metadata dir."""
    directory = git_dir / _METADATA_DIRECTORY
    dir_info = _lstat(directory)
    if dir_info is None or _is_link(dir_info) or not stat.S_ISDIR(dir_info.st_mode):
        return False
    try:
        resolved_dir = os.path.normcase(os.path.realpath(directory))
        resolved_path = os.path.normcase(os.path.realpath(path))
        if resolved_dir != anchor or os.path.commonpath([resolved_path, anchor]) != anchor:
            return False
    except (OSError, ValueError):
        return False
    entry = _lstat(path)
    return entry is not None and not _is_link(entry) and stat.S_ISREG(entry.st_mode)


def _remove_retired_metadata(git_dir: Path) -> None:
    anchor = os.path.normcase(os.path.realpath(git_dir / _METADATA_DIRECTORY))
    paths = _list_retired_metadata(git_dir)
    if not paths:
        return
    for path in paths:
        if _metadata_path_safe(git_dir, path, anchor):
            path.unlink(missing_ok=True)


def cleanup(root: str | Path, *, deadline: float | None = None) -> CleanupResult:
    """Remove retired instruction copies from one checkout. Never raises."""
    result = CleanupResult()
    try:
        root = Path(os.path.abspath(root))
        directories = _git_directories(root)
        if directories is None:
            return result
        git_dir, common_dir = directories
        _remove_retired_metadata(git_dir)
        state = _namespace_state(root)
        if state == "linked":
            result.failures.append(f"{NAMESPACE} redirects through a link; left it unchanged")
            return result
        if state == "directory":
            namespace = root / NAMESPACE
            if _nested_at_or_above(namespace, root):
                result.skipped.append(
                    f"left {NAMESPACE} unchanged because it is inside a nested Git repository"
                )
                return result
            anchor = os.path.normcase(os.path.realpath(namespace))
            files: list[Path] = []
            folders: list[Path] = []
            _collect(namespace, root, files, folders, result, deadline=deadline)
            tracked = _remove_untracked(root, git_dir, files, result, anchor=anchor, deadline=deadline)
            if tracked is not None:
                # Keep a directory Git tracks, such as an uninitialized submodule.
                _prune([
                    folder for folder in (*folders, namespace)
                    if not _protected(_relative(folder, root), tracked)
                ], root, anchor, result)
            if _namespace_state(root) != "absent":
                return result
        exclude = _contained_exclude(common_dir)
        if exclude is None:
            return result
        content = _read_exclude(exclude)
        if content is None or _without_rule(content) == content:
            return result
        if _other_worktree_has_namespace(root, deadline=deadline):
            return result
        result.exclude_removed = _remove_exclude_rule(common_dir)
    except _UnsafeExclude as exc:
        result.skipped.append(str(exc))
    except Exception as exc:  # noqa: BLE001 -- cleanup must stay non-fatal
        result.failures.append(f"{type(exc).__name__}: {exc}")
    return result
