"""Sunsettable doctor check for retired static instruction-projection artifacts.

Earlier releases copied plugin instruction templates into checkouts across three
retired locations:

* ``.github/instructions/agent-worktrees-generated/`` (plus its shared
  ``info/exclude`` rule and ``<git-dir>/agent-worktrees-local-guidance/``
  publisher metadata),
* ``.github/copilot/context-locals/``, and
* untracked ``*.local.instructions.md`` files under ``.github/instructions/``.

Session-start cleanup only touches checkouts that start a new session and only
cleans the newest namespace. This module scans registered repository anchors
and managed worktrees across projects so ``agent-worktrees doctor`` can report
leftovers read-only and ``agent-worktrees doctor --fix`` can remove them using
the same safety guards as :mod:`agent_worktrees.static_instructions`.

Keep this module self-contained so it can be retired cleanly once rollout is
complete.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
import os
from pathlib import Path
import stat

from . import (
    bare_anchor_sync,
    config as cfg,
    registry_paths,
    repos,
    repos_registry_reader,
    static_instructions as si,
    tracking,
)


@dataclass(frozen=True)
class CheckoutTarget:
    """One local Git checkout (or bare anchor) selected for inspection."""

    repo: str
    kind: str  # "anchor" | "worktree"
    path: Path
    worktree_id: str = ""
    is_bare: bool = False
    discovery_error: str = ""


@dataclass
class _CheckoutAudit:
    target: CheckoutTarget
    root: Path
    common_dir: Path | None
    generated_found: int = 0
    generated_removed: int = 0
    context_locals_found: int = 0
    context_locals_removed: int = 0
    local_instructions_found: int = 0
    local_instructions_removed: int = 0
    metadata_found: int = 0
    metadata_removed: int = 0
    retired_dirs_found: int = 0
    retired_dirs_removed: int = 0
    exclude_found: bool = False
    exclude_removed: bool = False
    namespace_blocked: bool = False
    skipped: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)

    @property
    def total_files_found(self) -> int:
        return (
            self.generated_found
            + self.context_locals_found
            + self.local_instructions_found
            + self.metadata_found
        )

    @property
    def total_files_removed(self) -> int:
        return (
            self.generated_removed
            + self.context_locals_removed
            + self.local_instructions_removed
            + self.metadata_removed
        )

    @property
    def has_activity(self) -> bool:
        return bool(
            self.total_files_found
            or self.total_files_removed
            or self.retired_dirs_found
            or self.retired_dirs_removed
            or self.exclude_found
            or self.exclude_removed
            or self.skipped
            or self.failures
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "repo": self.target.repo,
            "kind": self.target.kind,
            "worktree_id": self.target.worktree_id,
            "path": str(self.target.path),
            "generated_files": {
                "found": self.generated_found,
                "removed": self.generated_removed,
            },
            "context_locals_files": {
                "found": self.context_locals_found,
                "removed": self.context_locals_removed,
            },
            "local_instruction_files": {
                "found": self.local_instructions_found,
                "removed": self.local_instructions_removed,
            },
            "metadata_files": {
                "found": self.metadata_found,
                "removed": self.metadata_removed,
            },
            "retired_dirs": {
                "found": self.retired_dirs_found,
                "removed": self.retired_dirs_removed,
            },
            "exclude_rule": {
                "found": self.exclude_found,
                "removed": self.exclude_removed,
            },
            "skipped": list(self.skipped),
            "failures": list(self.failures),
        }


def _add_unique(items: list[str], message: str) -> None:
    if message not in items:
        items.append(message)


def _norm_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _real_key(path: Path) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def _is_plain_directory(path: Path) -> bool:
    try:
        info = si._lstat(path)
    except OSError:
        return False
    return info is not None and not si._is_link(info) and stat.S_ISDIR(info.st_mode)


def _clone_worktree_paths(
    root: Path, *, deadline: float | None,
) -> tuple[list[Path] | None, str | None]:
    """List non-bare worktree paths of *root*'s Git clone, or return an error."""
    try:
        listing = si._git(root, "worktree", "list", "--porcelain", "-z", deadline=deadline)
    except Exception as exc:  # noqa: BLE001 -- doctor must never crash on one broken repo
        return None, f"{type(exc).__name__}: {exc}"
    paths: list[Path] = []
    current: Path | None = None
    is_bare = False
    for raw in listing.split(b"\0"):
        if not raw:
            if current is not None and not is_bare:
                paths.append(current)
            current = None
            is_bare = False
            continue
        if raw.startswith(b"worktree "):
            current = Path(os.fsdecode(raw[len(b"worktree "):]))
        elif raw == b"bare":
            is_bare = True
    if current is not None and not is_bare:
        paths.append(current)
    return paths, None


def _read_repos_registry() -> tuple[repos.ReposRegistry | None, Path | None, str | None]:
    path: Path | None = None
    try:
        path = registry_paths.registry_path("repos.yaml", legacy_root=cfg.legacy_install_dir())
        return repos_registry_reader.read_registry(path, strict=True), path, None
    except Exception as exc:  # noqa: BLE001 -- report failed acquisition instead of crashing doctor
        return None, path, f"cannot read repos.yaml: {type(exc).__name__}: {exc}"


def _has_git_marker(path: Path) -> bool:
    try:
        return si._lstat(path / ".git") is not None
    except OSError:
        return True


def _safe_git_directories(path: Path) -> tuple[tuple[Path, Path] | None, str | None]:
    """Resolve Git directories without raising on unreadable or invalid pointers."""
    try:
        return si._git_directories(path), None
    except (OSError, UnicodeError, ValueError) as exc:
        return None, f"cannot resolve Git directories: {type(exc).__name__}: {exc}"


def _discover_checkouts(
    project_names: Sequence[str] = (),
    *,
    active_project: str = "",
    deadline: float | None = None,
) -> tuple[list[CheckoutTarget], Path | None, str | None]:
    """Return local checkouts, or fail closed if ``repos.yaml`` could not be read."""
    targets: list[CheckoutTarget] = []
    seen_abs: set[str] = set()
    seen_real: set[str] = set()
    reference_repos: set[str] = set()
    reference_paths: set[str] = set()
    reference_common_dirs: set[str] = set()

    def _is_reference_path(path: Path) -> bool:
        if _norm_key(path) in reference_paths or _real_key(path) in reference_paths:
            return True
        if not reference_common_dirs:
            return False
        dirs, _ = _safe_git_directories(path)
        if dirs is None:
            return False
        _, common_dir = dirs
        return (
            _norm_key(common_dir) in reference_common_dirs
            or _real_key(common_dir) in reference_common_dirs
        )

    def _add(target: CheckoutTarget) -> None:
        if target.repo in reference_repos:
            return
        if not _is_plain_directory(target.path):
            return
        if not target.is_bare and not _has_git_marker(target.path):
            return
        if _is_reference_path(target.path):
            return
        abs_key = _norm_key(target.path)
        real_key = _real_key(target.path)
        if abs_key in seen_abs or real_key in seen_real:
            return
        seen_abs.add(abs_key)
        seen_real.add(real_key)
        targets.append(target)

    registry, registry_path, registry_error = _read_repos_registry()
    if registry_error is not None:
        return [], registry_path, registry_error
    if registry is not None:
        for name in sorted(registry.repos):
            entry = registry.repos[name]
            if entry.repo_class != "reference":
                continue
            reference_repos.add(entry.name)
            raw_ref = entry.local_path()
            if not raw_ref:
                continue
            ref_path = Path(raw_ref)
            if not ref_path.is_absolute():
                continue
            reference_paths.add(_norm_key(ref_path))
            if _is_plain_directory(ref_path):
                reference_paths.add(_real_key(ref_path))
                dirs, _ = _safe_git_directories(ref_path)
                if dirs is not None:
                    _, common_dir = dirs
                    reference_common_dirs.add(_norm_key(common_dir))
                    reference_common_dirs.add(_real_key(common_dir))
                elif bare_anchor_sync.is_bare(ref_path):
                    reference_common_dirs.add(_norm_key(ref_path))
                    reference_common_dirs.add(_real_key(ref_path))

        for name in sorted(registry.repos):
            entry = registry.repos[name]
            if entry.repo_class == "reference":
                continue
            raw = entry.local_path()
            if not raw:
                continue
            anchor_path = Path(raw)
            if not anchor_path.is_absolute() or not _is_plain_directory(anchor_path):
                continue
            dirs, dir_err = _safe_git_directories(anchor_path)
            has_git = dirs is not None
            has_broken_git = dir_err is not None
            is_bare = (not has_git) and (not has_broken_git) and bare_anchor_sync.is_bare(anchor_path)
            linked: list[Path] = []
            discovery_error = ""
            if has_git or is_bare:
                listed, list_err = _clone_worktree_paths(anchor_path, deadline=deadline)
                if listed is None:
                    discovery_error = f"cannot list linked worktrees: {list_err}"
                else:
                    linked = listed
            if has_git or has_broken_git or is_bare:
                _add(
                    CheckoutTarget(
                        repo=entry.name,
                        kind="anchor",
                        path=anchor_path,
                        is_bare=is_bare,
                        discovery_error=discovery_error,
                    )
                )
            for wt_path in linked:
                if _norm_key(wt_path) == _norm_key(anchor_path):
                    continue
                _add(
                    CheckoutTarget(
                        repo=entry.name,
                        kind="worktree",
                        path=wt_path,
                        worktree_id=wt_path.name,
                    )
                )

    projects = sorted({*project_names, *([active_project] if active_project else [])})
    current_platform = cfg.detect_platform()
    for pname in projects:
        if pname in reference_repos:
            continue
        try:
            tracking_dir = cfg.project_dir(pname) / "worktrees"
        except Exception:  # noqa: BLE001 -- invalid project config must not abort doctor
            continue
        if not tracking_dir.is_dir():
            continue
        for record in tracking.list_records(tracking_dir):
            if record.platform and record.platform != current_platform:
                continue
            repo_name = record.repo or pname
            if repo_name in reference_repos:
                continue
            raw = record.worktree_path
            if not raw:
                continue
            wt_path = Path(raw)
            if not wt_path.is_absolute():
                continue
            _add(
                CheckoutTarget(
                    repo=repo_name,
                    kind="worktree",
                    path=wt_path,
                    worktree_id=record.worktree_id,
                )
            )

    return targets, registry_path, None


def discover_checkouts(
    project_names: Sequence[str] = (),
    *,
    active_project: str = "",
    deadline: float | None = None,
) -> list[CheckoutTarget]:
    """Return local registered anchors (non-reference) and managed worktrees."""
    targets, _, _ = _discover_checkouts(
        project_names, active_project=active_project, deadline=deadline,
    )
    return targets


def _tracked_stable(
    root: Path,
    git_dir: Path,
    namespace: str,
    *,
    deadline: float | None,
) -> set[str] | None:
    """Query tracked paths under *namespace*, retrying if the Git index moves."""
    for _attempt in range(si._EVIDENCE_ATTEMPTS):
        before = si._index_signature(git_dir)
        tracked = (
            si._tracked(root, deadline=deadline)
            if namespace == si.NAMESPACE
            else si._tracked_under(root, namespace, deadline=deadline)
        )
        if si._index_signature(git_dir) == before:
            return tracked
    return None


def _collect_retired_tree(
    directory: Path,
    root: Path,
    files: list[Path],
    directories: list[Path],
    skipped: list[str],
    failures: list[str],
    *,
    deadline: float | None,
) -> bool:
    """Walk a retired directory without following links or entering nested repos.

    Returns whether any unremovable obstacle (link, nested repository, or I/O
    error) was encountered inside *directory*.
    """
    blocked = False
    try:
        with os.scandir(directory) as iterator:
            entries = list(iterator)
    except OSError as exc:
        failures.append(f"cannot list {si._relative(directory, root)}: {exc.strerror or exc}")
        return True
    for entry in entries:
        si._remaining(deadline)
        path = Path(entry.path)
        try:
            info = entry.stat(follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError as exc:
            failures.append(f"cannot inspect {si._relative(path, root)}: {exc.strerror or exc}")
            blocked = True
            continue
        if si._is_link(info):
            _add_unique(skipped, f"left {si._relative(path, root)} unchanged because it is a link")
            blocked = True
            continue
        if stat.S_ISDIR(info.st_mode):
            if si._nested_repository(path):
                _add_unique(
                    skipped,
                    f"left {si._relative(path, root)} unchanged because it contains a nested Git repository",
                )
                blocked = True
                continue
            if _collect_retired_tree(
                path, root, files, directories, skipped, failures, deadline=deadline,
            ):
                blocked = True
            directories.append(path)
        elif stat.S_ISREG(info.st_mode):
            files.append(path)
        else:
            blocked = True
    return blocked


def _audit_retired_tree(
    root: Path,
    git_dir: Path,
    namespace: str,
    *,
    apply: bool,
    deadline: float | None,
    skipped: list[str],
    failures: list[str],
) -> tuple[int, int, int, int, bool]:
    """Inspect (and when *apply*, remove) one retired directory tree.

    Returns ``(files_found, files_removed, empty_dir_found, dirs_removed, blocked)``.
    """
    state = si._directory_state(root, namespace)
    if state == "absent":
        return 0, 0, 0, 0, False
    if state == "linked":
        failures.append(f"{namespace} redirects through a link; left it unchanged")
        return 0, 0, 0, 0, True

    tree_dir = root / namespace
    if si._nested_at_or_above(tree_dir, root):
        _add_unique(
            skipped,
            f"left {namespace} unchanged because it is inside a nested Git repository",
        )
        return 0, 0, 0, 0, True

    anchor = os.path.normcase(os.path.realpath(tree_dir))
    files: list[Path] = []
    folders: list[Path] = []
    walk_blocked = _collect_retired_tree(
        tree_dir, root, files, folders, skipped, failures, deadline=deadline,
    )

    if not apply:
        tracked = _tracked_stable(root, git_dir, namespace, deadline=deadline)
        if tracked is None:
            failures.append(
                f"the Git index kept changing while inspecting {namespace}"
            )
            return 0, 0, 0, 0, True
        untracked = [p for p in files if not si._protected(si._relative(p, root), tracked)]
        protected_folder = any(
            si._protected(si._relative(d, root), tracked) for d in (*folders, tree_dir)
        )
        blocked = walk_blocked or len(untracked) < len(files) or protected_folder
        empty_dir_found = 1 if (not untracked and not blocked) else 0
        return len(untracked), 0, empty_dir_found, 0, blocked

    cleanup_result = si.CleanupResult()
    tracked_after: set[str] | None
    if files:
        tracked_after = si._remove_untracked(
            root,
            git_dir,
            files,
            cleanup_result,
            anchor=anchor,
            deadline=deadline,
            namespace=namespace,
        )
    else:
        tracked_after = _tracked_stable(root, git_dir, namespace, deadline=deadline)
        if tracked_after is None:
            cleanup_result.failures.append(
                f"the Git index kept changing while cleaning {namespace}"
            )

    for message in cleanup_result.skipped:
        _add_unique(skipped, message)
    failures.extend(cleanup_result.failures)

    if tracked_after is None:
        return cleanup_result.removed, cleanup_result.removed, 0, 0, True

    untracked_count = sum(
        1 for p in files if not si._protected(si._relative(p, root), tracked_after)
    )
    prunable = [
        folder
        for folder in (*folders, tree_dir)
        if not si._protected(si._relative(folder, root), tracked_after)
    ]
    dirs_removed = si._prune(prunable, root, anchor, cleanup_result, namespace=namespace)
    for message in cleanup_result.skipped:
        _add_unique(skipped, message)
    empty_dir_found = 1 if (untracked_count == 0 and dirs_removed > 0) else 0
    still_present = si._directory_state(root, namespace) != "absent"
    return untracked_count, cleanup_result.removed, empty_dir_found, dirs_removed, still_present


def _collect_local_instructions(
    directory: Path,
    root: Path,
    files: list[Path],
    skipped: list[str],
    failures: list[str],
    *,
    deadline: float | None,
) -> None:
    """Collect ``*.local.instructions.md`` regular files below ``.github/instructions/``."""
    try:
        with os.scandir(directory) as iterator:
            entries = list(iterator)
    except OSError as exc:
        failures.append(f"cannot list {si._relative(directory, root)}: {exc.strerror or exc}")
        return
    generated_folded = si._folded(si.NAMESPACE)
    for entry in entries:
        si._remaining(deadline)
        path = Path(entry.path)
        rel = si._relative(path, root)
        if si._folded(rel) == generated_folded:
            continue
        try:
            info = entry.stat(follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError as exc:
            failures.append(f"cannot inspect {rel}: {exc.strerror or exc}")
            continue
        if si._is_link(info):
            if si._folded(entry.name).endswith(si.LOCAL_INSTRUCTION_SUFFIX):
                _add_unique(skipped, f"left {rel} unchanged because it is a link")
            continue
        if stat.S_ISDIR(info.st_mode):
            if si._nested_repository(path):
                _add_unique(
                    skipped,
                    f"left {rel} unchanged because it contains a nested Git repository",
                )
                continue
            _collect_local_instructions(path, root, files, skipped, failures, deadline=deadline)
        elif stat.S_ISREG(info.st_mode):
            if si._folded(entry.name).endswith(si.LOCAL_INSTRUCTION_SUFFIX):
                files.append(path)


def _prune_candidate_parents(
    removed_candidates: Sequence[Path],
    inst_dir: Path,
    root: Path,
    anchor: str,
    tracked: set[str],
    cleanup_result: si.CleanupResult,
) -> int:
    """Prune subdirectories strictly below ``.github/instructions/`` emptied by removal."""
    seen: set[str] = set()
    parents: list[Path] = []
    for path in removed_candidates:
        current = path.parent
        while current != inst_dir and inst_dir in current.parents:
            key = _norm_key(current)
            if key not in seen:
                seen.add(key)
                parents.append(current)
            current = current.parent
    parents.sort(key=lambda p: len(p.parts), reverse=True)
    prunable = [
        folder for folder in parents if not si._protected(si._relative(folder, root), tracked)
    ]
    return si._prune(
        prunable, root, anchor, cleanup_result, namespace=si.INSTRUCTIONS_NAMESPACE,
    )


def _audit_local_instructions(
    root: Path,
    git_dir: Path,
    *,
    apply: bool,
    deadline: float | None,
    skipped: list[str],
    failures: list[str],
) -> tuple[int, int, int]:
    """Inspect (and when *apply*, remove) untracked ``*.local.instructions.md`` files.

    Returns ``(files_found, files_removed, dirs_removed)``.
    """
    state = si._directory_state(root, si.INSTRUCTIONS_NAMESPACE)
    if state == "absent":
        return 0, 0, 0
    if state == "linked":
        failures.append(
            f"{si.INSTRUCTIONS_NAMESPACE} redirects through a link; left it unchanged"
        )
        return 0, 0, 0

    inst_dir = root / si.INSTRUCTIONS_NAMESPACE
    if si._nested_at_or_above(inst_dir, root):
        _add_unique(
            skipped,
            f"left {si.INSTRUCTIONS_NAMESPACE} unchanged because it is inside a nested Git repository",
        )
        return 0, 0, 0

    candidates: list[Path] = []
    _collect_local_instructions(inst_dir, root, candidates, skipped, failures, deadline=deadline)
    if not candidates:
        return 0, 0, 0

    if not apply:
        tracked = _tracked_stable(root, git_dir, si.INSTRUCTIONS_NAMESPACE, deadline=deadline)
        if tracked is None:
            failures.append(
                f"the Git index kept changing while inspecting {si.INSTRUCTIONS_NAMESPACE}"
            )
            return 0, 0, 0
        untracked = [p for p in candidates if not si._protected(si._relative(p, root), tracked)]
        return len(untracked), 0, 0

    anchor = os.path.normcase(os.path.realpath(inst_dir))
    cleanup_result = si.CleanupResult()
    tracked_after = si._remove_untracked(
        root,
        git_dir,
        candidates,
        cleanup_result,
        anchor=anchor,
        deadline=deadline,
        namespace=si.INSTRUCTIONS_NAMESPACE,
    )
    for message in cleanup_result.skipped:
        _add_unique(skipped, message)
    failures.extend(cleanup_result.failures)
    if tracked_after is None:
        return cleanup_result.removed, cleanup_result.removed, 0

    untracked_candidates = [
        p for p in candidates if not si._protected(si._relative(p, root), tracked_after)
    ]
    dirs_removed = _prune_candidate_parents(
        untracked_candidates, inst_dir, root, anchor, tracked_after, cleanup_result,
    )
    for message in cleanup_result.skipped:
        _add_unique(skipped, message)
    return len(untracked_candidates), cleanup_result.removed, dirs_removed


def _audit_metadata(
    git_dir: Path,
    *,
    apply: bool,
    skipped: list[str],
    failures: list[str],
) -> tuple[int, int]:
    """Inspect (and when *apply*, remove) retired local-guidance metadata files."""
    anchor = os.path.normcase(os.path.realpath(git_dir / si._METADATA_DIRECTORY))
    paths = si._list_retired_metadata(git_dir)
    if not paths or not apply:
        return len(paths), 0
    removed = 0
    for path in paths:
        if not si._metadata_path_safe(git_dir, path, anchor):
            if si._lstat(path) is not None:
                _add_unique(
                    skipped,
                    f"left retired metadata {path.name} unchanged because "
                    f"{si._METADATA_DIRECTORY} is no longer a plain directory",
                )
            continue
        try:
            path.unlink()
            removed += 1
        except FileNotFoundError:
            pass
        except OSError as exc:
            failures.append(f"cannot remove retired metadata {path.name}: {exc.strerror or exc}")
    return len(paths), removed


def _audit_one_checkout(
    target: CheckoutTarget,
    *,
    apply: bool,
    deadline: float | None,
) -> _CheckoutAudit | None:
    root = Path(os.path.abspath(str(target.path)))
    initial_failures = [target.discovery_error] if target.discovery_error else []
    if target.is_bare:
        return _CheckoutAudit(
            target=target,
            root=root,
            common_dir=root,
            failures=initial_failures,
        )
    directories, dir_err = _safe_git_directories(root)
    if dir_err is not None:
        return _CheckoutAudit(
            target=target,
            root=root,
            common_dir=None,
            namespace_blocked=True,
            failures=[*initial_failures, dir_err],
        )
    if directories is None:
        return None
    git_dir, common_dir = directories
    audit = _CheckoutAudit(
        target=target, root=root, common_dir=common_dir, failures=initial_failures,
    )
    try:
        gen_found, gen_removed, gen_dir_found, gen_dirs_removed, gen_blocked = _audit_retired_tree(
            root,
            git_dir,
            si.NAMESPACE,
            apply=apply,
            deadline=deadline,
            skipped=audit.skipped,
            failures=audit.failures,
        )
        audit.generated_found = gen_found
        audit.generated_removed = gen_removed
        audit.retired_dirs_found += gen_dir_found
        audit.retired_dirs_removed += gen_dirs_removed
        audit.namespace_blocked = gen_blocked

        meta_found, meta_removed = _audit_metadata(
            git_dir, apply=apply, skipped=audit.skipped, failures=audit.failures,
        )
        audit.metadata_found = meta_found
        audit.metadata_removed = meta_removed

        ctx_found, ctx_removed, ctx_dir_found, ctx_dirs_removed, _ = _audit_retired_tree(
            root,
            git_dir,
            si.CONTEXT_LOCALS_NAMESPACE,
            apply=apply,
            deadline=deadline,
            skipped=audit.skipped,
            failures=audit.failures,
        )
        audit.context_locals_found = ctx_found
        audit.context_locals_removed = ctx_removed
        audit.retired_dirs_found += ctx_dir_found
        audit.retired_dirs_removed += ctx_dirs_removed

        loc_found, loc_removed, loc_dirs_removed = _audit_local_instructions(
            root,
            git_dir,
            apply=apply,
            deadline=deadline,
            skipped=audit.skipped,
            failures=audit.failures,
        )
        audit.local_instructions_found = loc_found
        audit.local_instructions_removed = loc_removed
        audit.retired_dirs_removed += loc_dirs_removed
    except Exception as exc:  # noqa: BLE001 -- per-checkout audit must stay non-fatal
        audit.failures.append(f"{type(exc).__name__}: {exc}")
        audit.namespace_blocked = True
    return audit


def _audit_shared_excludes(
    audits: Sequence[_CheckoutAudit],
    *,
    apply: bool,
    deadline: float | None,
) -> None:
    """Inspect or clean ``info/exclude`` once per unique Git common directory."""
    groups: dict[str, list[_CheckoutAudit]] = {}
    for audit in audits:
        if audit.common_dir is None:
            continue
        groups.setdefault(_norm_key(audit.common_dir), []).append(audit)

    for group in groups.values():
        rep = next((a for a in group if a.target.kind == "anchor"), group[0])
        common_dir = rep.common_dir
        if common_dir is None:
            continue
        try:
            exclude = si._contained_exclude(common_dir)
            if exclude is None:
                continue
            content = si._read_exclude(exclude)
            if content is None or si._without_rule(content) == content:
                continue

            if apply:
                own_present = (
                    False if rep.target.is_bare else si._namespace_state(rep.root) != "absent"
                )
                still_present = (
                    own_present or si._other_worktree_has_namespace(rep.root, deadline=deadline)
                )
                if still_present:
                    _add_unique(
                        rep.skipped,
                        f"kept {si.EXCLUDE_RULE} in info/exclude because a worktree "
                        f"still has {si.NAMESPACE}",
                    )
                    continue
                rep.exclude_found = True
                rep.exclude_removed = si._remove_exclude_rule(common_dir)
            else:
                scanned_by_key = {_norm_key(a.root): a for a in group if not a.target.is_bare}
                worktrees, _ = _clone_worktree_paths(rep.root, deadline=deadline)
                if worktrees is None:
                    retained = True
                else:
                    retained = any(
                        (
                            scanned_by_key[_norm_key(wt)].namespace_blocked
                            if _norm_key(wt) in scanned_by_key
                            else si._namespace_state(wt) != "absent"
                        )
                        for wt in worktrees
                    )
                if retained:
                    _add_unique(
                        rep.skipped,
                        f"kept {si.EXCLUDE_RULE} in info/exclude because a worktree "
                        f"still retains {si.NAMESPACE}",
                    )
                    continue
                rep.exclude_found = True
        except si._UnsafeExclude as exc:
            _add_unique(rep.skipped, str(exc))
        except Exception as exc:  # noqa: BLE001 -- exclude audit must stay non-fatal
            rep.failures.append(f"{type(exc).__name__}: {exc}")


def audit_targets(
    targets: Sequence[CheckoutTarget],
    *,
    apply: bool = False,
    deadline: float | None = None,
) -> dict[str, object]:
    """Audit (and with *apply*, clean) retired projection artifacts on *targets*."""
    audits: list[_CheckoutAudit] = []
    for target in targets:
        audit = _audit_one_checkout(target, apply=apply, deadline=deadline)
        if audit is not None:
            audits.append(audit)

    _audit_shared_excludes(audits, apply=apply, deadline=deadline)

    active = [audit for audit in audits if audit.has_activity]
    return {
        "mode": "fix" if apply else "report",
        "checked": len(audits),
        "affected": len(active),
        "files_found": sum(a.total_files_found for a in audits),
        "files_removed": sum(a.total_files_removed for a in audits),
        "dirs_found": sum(a.retired_dirs_found for a in audits),
        "dirs_removed": sum(a.retired_dirs_removed for a in audits),
        "exclude_rules_found": sum(1 for a in audits if a.exclude_found),
        "exclude_rules_removed": sum(1 for a in audits if a.exclude_removed),
        "skipped_count": sum(len(a.skipped) for a in audits),
        "failure_count": sum(len(a.failures) for a in audits),
        "items": [audit.to_dict() for audit in active],
    }


def doctor_report(
    project_names: Sequence[str] = (),
    *,
    active_project: str = "",
    apply: bool = False,
    deadline: float | None = None,
) -> dict[str, object]:
    """Discover local checkouts and audit/clean retired instruction projections."""
    targets, registry_path, registry_error = _discover_checkouts(
        project_names,
        active_project=active_project,
        deadline=deadline,
    )
    if registry_error is not None:
        failure = (
            f"{registry_error}; skipped retired-projection scan to protect "
            "reference repositories"
        )
        registry_target = CheckoutTarget(
            repo="repos.yaml",
            kind="registry",
            path=registry_path or Path("repos.yaml"),
        )
        registry_audit = _CheckoutAudit(
            target=registry_target,
            root=registry_target.path,
            common_dir=None,
            failures=[failure],
        )
        return {
            "mode": "fix" if apply else "report",
            "checked": 0,
            "affected": 1,
            "files_found": 0,
            "files_removed": 0,
            "dirs_found": 0,
            "dirs_removed": 0,
            "exclude_rules_found": 0,
            "exclude_rules_removed": 0,
            "skipped_count": 0,
            "failure_count": 1,
            "items": [registry_audit.to_dict()],
        }
    return audit_targets(targets, apply=apply, deadline=deadline)
