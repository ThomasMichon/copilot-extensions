"""Receiving-ledger and Git proof for checkouts outside today's allocation root."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from . import config as cfg, git_ops

if TYPE_CHECKING:
    from .tracking import WorktreeRecord
    from .tracking_claims import ClaimRef


def _git(directory: Path, *args: str) -> str:
    try:
        return git_ops.git(
            *args, cwd=directory, timeout=10, kill_tree=True,
            isolated_repository=True,
        ).stdout.strip()
    except subprocess.TimeoutExpired as exc:
        raise ValueError("retained checkout Git proof timed out; authority is unavailable") from exc


def require_git_checkout(checkout: Path, anchor: Path, branch: str) -> None:
    if not checkout.is_absolute() or checkout.resolve() != checkout.absolute():
        raise ValueError("retained checkout must be an absolute nonredirected path")
    if not checkout.is_dir() or checkout.is_symlink() or not (checkout / ".git").is_file():
        raise ValueError("retained checkout is not an ordinary linked Git worktree")
    if Path(_git(checkout, "rev-parse", "--show-toplevel")).resolve() != checkout.resolve():
        raise ValueError("retained checkout is not its Git root")
    common = "rev-parse", "--path-format=absolute", "--git-common-dir"
    if Path(_git(checkout, *common)).resolve() != Path(_git(anchor, *common)).resolve():
        raise ValueError("retained checkout belongs to another Git family")
    if _git(checkout, "symbolic-ref", "--short", "HEAD") != branch:
        raise ValueError("retained checkout branch conflicts with its ledger")
    entries = _git(anchor, "worktree", "list", "--porcelain", "-z").split("\0")
    if f"worktree {checkout}" not in entries and not any(
        field.startswith("worktree ")
        and Path(field[9:]).resolve() == checkout.resolve()
        for field in entries
    ):
        raise ValueError("retained checkout has no Git worktree registration")
    administrative = Path(_git(checkout, "rev-parse", "--absolute-git-dir"))
    if administrative.parent.resolve() != Path(_git(anchor, *common)).resolve() / "worktrees":
        raise ValueError("retained checkout is not a linked checkout of the receiving anchor")
    backpointer = Path((administrative / "gitdir").read_text(encoding="utf-8").strip())
    if not backpointer.is_absolute():
        backpointer = administrative / backpointer
    if backpointer.resolve() != (checkout / ".git").resolve():
        raise ValueError("Git worktree registration points at another location")


def _gitdir_marker(checkout: Path) -> Path:
    marker = checkout / ".git"
    if marker.is_symlink() or not marker.is_file():
        raise ValueError("local checkout has no ordinary linked-worktree marker")
    text = marker.read_text(encoding="utf-8").strip()
    if not text.startswith("gitdir: ") or "\n" in text:
        raise ValueError("invalid linked-worktree marker")
    return (checkout / text.removeprefix("gitdir: ")).resolve()


def _git_directory(anchor: Path) -> Path:
    if not anchor.is_absolute():
        raise ValueError("receiving anchor must be absolute")
    marker = anchor / ".git"
    if marker.is_file():
        common = _gitdir_marker(anchor)
        shared = common / "commondir"
        if shared.is_file():
            administrative = common
            relative = shared.read_text(encoding="utf-8").strip()
            if not relative:
                raise ValueError("receiving anchor has an empty common directory")
            common = (common / relative).resolve()
            backpointer = (administrative / "gitdir").read_text(encoding="utf-8").strip()
            if (
                administrative.parent != common / "worktrees" or not backpointer
                or (administrative / backpointer).resolve() != marker.resolve()
            ):
                raise ValueError("receiving linked anchor registration points at another location")
    else:
        common = marker if marker.is_dir() else anchor
    common = common.resolve()
    if not (common / "HEAD").is_file() or not (common / "objects").is_dir():
        raise ValueError("receiving anchor is not a Git repository")
    return common


def _require_linked_checkout(checkout: Path, anchor: Path) -> str:
    """Read Git's own reciprocal membership without starting Git on entry."""
    if not checkout.is_absolute() or checkout.resolve() != checkout.absolute():
        raise ValueError("local checkout must be an absolute nonredirected path")
    marker = checkout / ".git"
    administrative = _gitdir_marker(checkout)
    common = _git_directory(anchor)
    if administrative.parent != common / "worktrees":
        raise ValueError("local checkout belongs to another Git family")
    shared = (administrative / "commondir").read_text(encoding="utf-8").strip()
    if not shared or (administrative / shared).resolve() != common:
        raise ValueError("linked-worktree common directory conflicts with its receiving anchor")
    backpointer = (administrative / "gitdir").read_text(encoding="utf-8").strip()
    if not backpointer or (administrative / backpointer).resolve() != marker.resolve():
        raise ValueError("Git worktree registration points at another location")
    head = (administrative / "HEAD").read_text(encoding="utf-8").strip()
    if not head:
        raise ValueError("linked-worktree registration has no HEAD")
    return head


def _absent(path: Path) -> bool:
    """Only a missing path is absent; any other ``lstat`` error propagates."""
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def _receiving_repo(
    record: WorktreeRecord, config: cfg.Config, *, retired: bool = False,
) -> cfg.RepoConfig | None:
    """The receiving repo when *record* is its actual local ledger, else ``None``.

    *retired* proves the same ledger membership for a checkout that no longer
    exists on disk instead of requiring its linked-worktree marker.
    """
    from . import record_cache, tracking

    repo = config.repos.get(record.repo)
    if repo is None or config.repo_name != record.repo or config.platform != cfg.detect_platform():
        return None
    checkout = Path(record.worktree_path)
    ledger = cfg.project_dir(record.repo) / "worktrees" / f"{record.worktree_id}.yaml"
    if (
        not checkout.is_absolute()
        or Path(record.worktree_id).name != record.worktree_id
        or "/" in record.worktree_id or "\\" in record.worktree_id
        or ledger.is_symlink() or not ledger.is_file()
        or record.yaml_path is None
        or record.yaml_path.resolve() != ledger.resolve()
        or ledger.resolve().parent != ledger.parent.resolve()
    ):
        return None
    if retired:
        if record.worktree_id == "@anchor" or not _absent(checkout):
            return None
    elif record.worktree_id != "@anchor" and not (checkout / ".git").is_file():
        return None
    current = record_cache.cached_load(ledger, tracking._load_record_uncached)
    if (
        record.receiving_allocation_present and not current.receiving_allocation_present
        and record.receiving_allocation != current.receiving_allocation
    ):
        from .receiving_allocation import recover_missing, require_record

        if not recover_missing(current, ledger.parent, upgrade_journal=False):
            return None
        require_record(current, config, local_record=True)
    fields = (
        "repo", "worktree_id", "worktree_path", "branch", "creation_nonce",
        "checkout_managed",
        "owner_ref", "pair_ref", "receiving_allocation", "receiving_allocation_present",
    )
    if any(getattr(current, field) != getattr(record, field) for field in fields):
        return None
    return repo


def _local_head(record: WorktreeRecord, config: cfg.Config) -> str | None:
    """Prove a retained local checkout without consulting machine topology."""
    try:
        repo = _receiving_repo(record, config)
        if repo is None:
            return None
        checkout = Path(record.worktree_path)
        if record.worktree_id == "@anchor":
            if checkout != Path(repo.anchor) or checkout.resolve() != checkout.absolute():
                return None
            return (_git_directory(checkout) / "HEAD").read_text(encoding="utf-8").strip() or None
        return _require_linked_checkout(checkout, Path(repo.anchor))
    except (AttributeError, KeyError, TypeError, OSError, ValueError, RuntimeError, cfg.yaml.YAMLError, git_ops.GitError):
        return None


def is_local(record: WorktreeRecord, config: cfg.Config) -> bool:
    """Prove receiving-store membership, independent of the current branch."""
    return _local_head(record, config) is not None


def recorded_branch_matches(record: WorktreeRecord, config: cfg.Config) -> bool | None:
    """Separate branch-sensitive custody from ordinary local entry."""
    if record.worktree_id == "@anchor":
        return None
    head = _local_head(record, config)
    if head is None:
        return None
    return bool(record.branch) and head == f"ref: refs/heads/{record.branch}"


def matches(record: WorktreeRecord, config: cfg.Config) -> bool:
    """Prove an original managed checkout outside today's allocation root."""
    if Path(record.worktree_path).name != record.worktree_id or not is_local(record, config):
        return False
    try:
        require_git_checkout(Path(record.worktree_path), Path(config.default_repo.anchor), record.branch)
        return True
    except (OSError, ValueError, RuntimeError, git_ops.GitError):
        return False


def _within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _live_roots(config: cfg.Config) -> list[Path]:
    """Anchors and effective worktree roots of every locally registered project.

    Raises when the registry or any project's configuration is unreadable, so
    an unknown live namespace never reads as "outside every namespace".
    """
    from .allocation_link_discovery import registered_projects

    configs = [config] + [
        cfg.load_project_config(name, include_control_plane_related_pr=False)
        for name in sorted(registered_projects() - {config.repo_name})
    ]
    return [
        Path(root).expanduser()
        for loaded in configs for repo in loaded.repos.values()
        for root in (repo.anchor, repo.worktree_root) if root
    ]


#: Per-anchor registration inventory, reused while the stat fingerprint of
#: Git's own ``worktrees/*/gitdir`` files is unchanged.
_INVENTORY: dict[Path, tuple[tuple[tuple[str, int, int], ...], frozenset[str]]] = {}


def _registered_checkouts(anchor: Path) -> frozenset[str]:
    """Checkouts Git registers for *anchor*, read from its validated Git directory.

    Reads the same ``<common>/worktrees/<name>/gitdir`` files ``git worktree
    list`` reports (stale, prunable entries included) without starting Git, so
    nothing here can stall a caller that holds a record lock. Raises when the
    anchor is no longer a Git root or an entry is unreadable.
    """
    common = _git_directory(anchor)
    admin = common / "worktrees"
    try:
        names = sorted(entry.name for entry in os.scandir(admin))
    except FileNotFoundError:
        names = []
    markers = [admin / name / "gitdir" for name in names]
    stats = [marker.stat() for marker in markers]
    fingerprint = tuple(
        (name, stat.st_mtime_ns, stat.st_size) for name, stat in zip(names, stats)
    )
    cached = _INVENTORY.get(common)
    if cached is not None and cached[0] == fingerprint:
        return cached[1]
    registered: set[str] = set()
    for marker in markers:
        text = marker.read_text(encoding="utf-8").strip()
        if not text:
            raise ValueError("Git worktree registration has an empty gitdir")
        target = Path(text)
        if not target.is_absolute():
            target = marker.parent / target
        registered.add(os.path.normcase(str(target.resolve().parent)))
    inventory = frozenset(registered)
    _INVENTORY[common] = fingerprint, inventory
    return inventory


def retired_matches(record: WorktreeRecord, config: cfg.Config) -> bool:
    """Prove an original checkout outside today's root that is already gone.

    After a ``worktree_root`` relocation, a record's original checkout can be
    removed so :func:`matches` has no Git checkout left to prove. Accept it
    only when the actual local ledger still matches, nothing exists at the
    recorded path (not even a link), the path is named for the worktree id,
    lies in no locally registered project's live namespace, and the receiving
    anchor's Git no longer registers it (``git worktree prune`` drops stale
    entries).
    """
    checkout = Path(record.worktree_path)
    if checkout.name != record.worktree_id:
        return False
    try:
        repo = _receiving_repo(record, config, retired=True)
        if repo is None:
            return False
        if any(_within(checkout, root) for root in _live_roots(config)):
            return False
        target = os.path.normcase(str(checkout.resolve()))
        return target not in _registered_checkouts(Path(repo.anchor))
    except (
        AttributeError, KeyError, TypeError, OSError, ValueError, RuntimeError,
        cfg.yaml.YAMLError, git_ops.GitError,
    ):
        return False


def resolve_owner(
    ref: ClaimRef | None, config: cfg.Config, *, child: WorktreeRecord | None = None,
) -> Path | None:
    """Resolve an original qualified owner through its actual local ledger."""
    from . import execution_spaces, tracking

    if ref is None or not ref.is_qualified or ref.project is None:
        return None
    if (
        not cfg._PROJECT_NAME_RE.fullmatch(ref.project)
        or Path(ref.worktree_id).name != ref.worktree_id
        or "/" in ref.worktree_id or "\\" in ref.worktree_id
    ):
        return None
    try:
        path = cfg.project_dir(ref.project) / "worktrees" / f"{ref.worktree_id}.yaml"
        if not path.is_file() or path.is_symlink():
            return None
        record = tracking.load_record(path)
        if ref.machine != record.execution_machine:
            from .tracking_lookup import local_pair_subjects, original_owned_claim

            paired = (
                child is not None and child.owner_ref == child.pair_ref
                and child.pair_claim_ref == ref and local_pair_subjects(child, record)
            )
            ordinary = (
                child is not None and child.owner_claim_ref == ref
                and original_owned_claim(child, record) is not None
            )
            if not (paired or ordinary):
                return None
        receiving = config if config.repo_name == ref.project else execution_spaces.project_record_config(record)
        if is_local(record, receiving):
            return path
    except (AttributeError, KeyError, TypeError, OSError, ValueError, RuntimeError, cfg.yaml.YAMLError, git_ops.GitError):
        pass
    return None
