"""Receiving-ledger and Git proof for checkouts outside today's allocation root."""

from __future__ import annotations

import contextlib
from contextvars import ContextVar
import copy
import os
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from . import config as cfg, git_ops

_retired_finalized_cleanup: ContextVar[bool] = ContextVar(
    "retired_finalized_owner_cleanup", default=False,
)


@contextlib.contextmanager
def retired_finalized_cleanup_scope() -> Iterator[None]:
    """Scope retired-parent proof strictly to cleanup of already-finalized records."""
    token = _retired_finalized_cleanup.set(True)
    try:
        yield
    finally:
        _retired_finalized_cleanup.reset(token)


def retired_finalized_cleanup_active() -> bool:
    return _retired_finalized_cleanup.get()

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
    from . import config_cache, record_cache, tracking

    repo = config.repos.get(record.repo)
    if (
        repo is None or config.repo_name != record.repo
        or config.platform != config_cache.memoize_in_scope(cfg.detect_platform)
    ):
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
    # Read-only comparison; only the recovery branch below needs its own copy.
    current = record_cache.cached_load(ledger, tracking._load_record_uncached, copy_result=False)
    if (
        record.receiving_allocation_present and not current.receiving_allocation_present
        and record.receiving_allocation != current.receiving_allocation
    ):
        from .receiving_allocation import recover_missing, require_record

        current = copy.deepcopy(current)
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


_Pair = tuple[Path, Path]


def _project_roots(name: str) -> list[_Pair]:
    """``(anchor, effective worktree root)`` of each repo of project *name*, read strictly.

    Uses the same machine-local layers and registry fallback the project loader
    does, but only those YAML files: no in-repo settings and no Git. A repo with
    no path for this platform contributes nothing; an unreadable layer raises.
    """
    from dropin_registry import ScanAuthority
    from .config_acquisition import capture_config_observations

    with capture_config_observations() as observations:
        global_raw, machine_raw = cfg._machine_config_layers(
            cfg.project_dir(name) / "config.yaml", project=name, strict=True,
        )
    if any(
        item.authority is ScanAuthority.INDETERMINATE
        and item.stage in ("config-yaml", "config-dropins", "config-dropin-entry")
        for item in observations
    ):
        raise ValueError(f"project {name!r} settings are unreadable")
    platform = str(machine_raw.get("platform") or global_raw.get("platform") or cfg.detect_platform())
    entries = machine_raw.get("repos") or {}
    if not isinstance(entries, dict):
        raise ValueError(f"project {name!r} has a malformed repos map")
    pairs: list[_Pair] = []
    for repo in sorted({name, *entries}):
        entry = entries.get(repo) or {}
        if not isinstance(entry, dict):
            raise ValueError(f"project {name!r} has a malformed repos entry")
        anchor = entry.get("anchor") or cfg._resolve_anchor_from_registry(repo, platform, strict=True)
        if not anchor:
            continue
        root = entry.get("worktree_root") or cfg.derive_worktree_root(anchor)
        pairs.append((Path(str(anchor)).expanduser(), Path(str(root)).expanduser()))
    return pairs


def _stamp(paths: list[Path]) -> tuple[tuple[str, int, int], ...]:
    stamps: list[tuple[str, int, int]] = []
    for path in paths:
        try:
            stat = path.stat()
            stamps.append((str(path), stat.st_mtime_ns, stat.st_size))
        except FileNotFoundError:
            stamps.append((str(path), -1, -1))
    return tuple(stamps)


_Stamp = tuple[tuple[str, int, int], ...]


def _registries() -> list[Path]:
    from . import installer, repos

    return [installer.projects_yaml_path(), repos._repos_yaml_path()]


#: Registered project names, reused while both registries' stats are unchanged.
_NAMES: list[tuple[_Stamp, frozenset[str]]] = []


def _registered_names() -> frozenset[str]:
    from .allocation_link_discovery import registered_projects

    stamp = _stamp(_registries())
    if _NAMES and _NAMES[0][0] == stamp:
        return _NAMES[0][1]
    names = frozenset(registered_projects())
    _NAMES[:] = [(stamp, names)]
    return names


def _has_dropins(name: str) -> bool:
    try:
        with os.scandir(cfg.project_dir(name) / "config.d") as entries:
            return any(True for _ in entries)
    except FileNotFoundError:
        return False


#: Each other project's ``(anchor, root)`` pairs, reused while the stats of both
#: registries (an anchor can come from ``repos.yaml`` alone), the global
#: config, and the project's ``config.yaml`` and ``config.d`` directory are
#: unchanged. A project with a ``config.d`` entry is never cached -- a managed
#: pointer's target and plugin activation are not fingerprinted -- but that
#: rereads only that project, not the whole roster.
_PROJECTS: dict[str, tuple[_Stamp, list[_Pair]]] = {}


def _cached_project_roots(name: str, registries: list[Path]) -> list[_Pair]:
    project = cfg.project_dir(name)
    stamp = _stamp([*registries, cfg.global_config_path(), project / "config.yaml", project / "config.d"])
    cached = _PROJECTS.get(name)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    _PROJECTS.pop(name, None)
    pairs = _project_roots(name)
    if not _has_dropins(name):
        _PROJECTS[name] = stamp, pairs
    return pairs


def _live_namespaces(config: cfg.Config) -> list[_Pair]:
    """``(anchor, effective worktree root)`` of every locally registered project.

    Raises when the registry or any project's configuration, the receiving
    project's included, is unreadable, so an unknown live namespace never
    reads as "outside every namespace". Projects are read from YAML only. Once warm (see :func:`prepare`), a
    caller holding a record lock pays two ``stat`` calls for the registries
    plus five per other project.
    """
    own = [
        (Path(repo.anchor).expanduser(),
         Path(repo.worktree_root or cfg.derive_worktree_root(repo.anchor)).expanduser())
        for repo in config.repos.values() if repo.anchor
    ]
    registries = _registries()
    # The receiving project is read strictly too: the loaded config falls back
    # to defaults when its YAML is unreadable, which could hide its real root.
    names = sorted(_registered_names() | {config.repo_name})
    return own + [pair for name in names for pair in _cached_project_roots(name, registries)]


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
        from .checkout_hydration_catalog import entry_path

        entry_file = entry_path(checkout.parent, record.worktree_id)
        try:
            entry_file.lstat()
            return False
        except FileNotFoundError:
            if entry_file.parent.is_symlink():
                return False
        repo = _receiving_repo(record, config, retired=True)
        if repo is None:
            return False
        namespaces = _live_namespaces(config)
        if any(_within(checkout, path) for pair in namespaces for path in pair):
            return False
        target = os.path.normcase(str(checkout.resolve()))
        receiving = Path(repo.anchor).expanduser()
        return not any(target in inventory for inventory in _inventories(receiving, namespaces))
    except (
        AttributeError, KeyError, TypeError, OSError, ValueError, RuntimeError,
        cfg.yaml.YAMLError, git_ops.GitError,
    ):
        return False


def _inventories(receiving: Path, namespaces: list[_Pair]) -> list[frozenset[str]]:
    """Every registered anchor's Git worktree inventory.

    The receiving anchor must be a Git root. Another project's anchor that does
    not exist on this machine can register nothing and is skipped; one that
    exists must be readable.
    """
    inventories = [_registered_checkouts(receiving)]
    seen = {os.path.normcase(str(receiving))}
    for anchor, _ in namespaces:
        key = os.path.normcase(str(anchor))
        if key in seen:
            continue
        seen.add(key)
        try:
            anchor.lstat()
        except FileNotFoundError:
            continue
        inventories.append(_registered_checkouts(anchor))
    return inventories


def record_only_state(
    record: WorktreeRecord, anchor: str, *, retired: bool | None = None,
) -> git_ops.WorktreeStateInfo | None:
    """Cleanup's liveness for a record admitted as a verified retired checkout.

    Raises like ``require_cleanup_identity``. Returns ``None`` unless admitted;
    paired members (other than a harness anchor) stay on the receipt-backed
    joint cleanup path. Once admitted, anything that later appears at the path
    is a replacement, which the reaper's record-only path defers on.
    *retired* carries a disposition the caller already admitted, so a
    replacement that appears afterwards cannot revoke it.
    """
    from .execution_spaces import require_cleanup_identity

    paired = any((record.pair_id, record.pair_role, record.pair_ref, record.pair_kind)) and not (
        record.pair_kind == "anchor" and record.pair_role == "harness"
    )
    if retired is None:
        retired = require_cleanup_identity(record, anchor)
    if not retired or paired:
        return None
    state = git_ops.WorktreeState.COMPLETED if record.status == "finalized" else git_ops.WorktreeState.GONE
    return git_ops.WorktreeStateInfo(state=state, retired_checkout=True)


def prepare_record(yaml_path: Path, repo: cfg.RepoConfig) -> None:
    """:func:`prepare` for a ledger outside *repo*'s current root, before cleanup
    takes its locks. Best effort; a record under today's root costs one load."""
    from . import tracking

    try:
        record = tracking.load_record(yaml_path)
        if Path(record.worktree_path).parent == Path(repo.worktree_root).expanduser():
            return
        from .execution_spaces import project_record_config

        prepare(project_record_config(record))
    except Exception:
        return


@contextlib.contextmanager
def prepared_record(yaml_path: Path, repo: cfg.RepoConfig) -> Iterator[None]:
    """Run :func:`prepare_record` at this point in a ``with`` chain."""
    prepare_record(yaml_path, repo)
    yield


def prepare(config: cfg.Config) -> None:
    """Warm the namespace and inventory caches before a record lock is taken.

    Best effort: :func:`retired_matches` still rechecks every fingerprint under
    the lock and rereads anything that changed, so a failure here only moves
    the cost back under the lock.
    """
    try:
        namespaces = _live_namespaces(config)
        for anchor, _ in namespaces:
            try:
                _registered_checkouts(anchor)
            except (OSError, ValueError, RuntimeError, git_ops.GitError):
                continue
    except Exception:
        return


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
        reporting_context = (
            child._reporting_context
            if child is not None and ref.project == child.repo
            else None
        )
        record = tracking.load_record(
            path, copy_result=False, reporting_context=reporting_context,
        )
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
        from .checkout_hydration_catalog import placement_matches

        if is_local(record, receiving) or placement_matches(record, receiving):
            return path
    except (AttributeError, KeyError, TypeError, OSError, ValueError, RuntimeError, cfg.yaml.YAMLError, git_ops.GitError):
        pass
    return None


def resolve_retired_finalized_owner(
    ref: ClaimRef | None, config: cfg.Config, *, child: WorktreeRecord,
) -> Path | None:
    """Resolve a same-host absent-checkout parent ledger during cleanup of a finalized child.

    Guards the actual cross-space and live-claim invariants without spawning
    Git or mux subprocesses on an absent-checkout parent:
    - Never applies to active/unfinalized children or paired knowledge companions.
    - Requires same-host reporter, non-dehydrated local parent ledger whose
      checkout is absent on disk and unregistered in Git's worktree inventory
      (still rejecting raw ``rmtree`` and dehydrated checkouts), and a unique
      settled claim (``released``, ``abandoned``, or ``at-rest``). An active
      parent whose checkout exists already admits cleanup of a finalized child
      via :func:`resolve_owner`; accepting the same settled-claim proof when
      its checkout was unregistered avoids permanent deadlocks.
    """
    from . import execution_spaces, tracking
    from .checkout_hydration_catalog import is_dehydrated
    from .record_reporting import same_reporter

    if (
        getattr(child, "status", None) != "finalized"
        or getattr(child, "receiving_allocation_present", False)
        or getattr(child, "pair_role", None) == "knowledge"
        or ref is None or not ref.is_qualified or ref.project is None
        or child.owner_claim_ref != ref
    ):
        return None
    if (
        not cfg._PROJECT_NAME_RE.fullmatch(ref.project)
        or Path(ref.worktree_id).name != ref.worktree_id
        or ref.worktree_id in {"", ".", "..", "@anchor"}
        or "/" in ref.worktree_id or "\\" in ref.worktree_id
    ):
        return None
    try:
        path = cfg.project_dir(ref.project) / "worktrees" / f"{ref.worktree_id}.yaml"
        if not path.is_file() or path.is_symlink():
            return None
        reporting_context = child._reporting_context if ref.project == child.repo else None
        parent = tracking.load_record(path, copy_result=False, reporting_context=reporting_context)
        if (
            parent.status not in {"active", "complete", "completed", "finalized", "archived"}
            or is_dehydrated(parent)
        ):
            return None
        if any(
            getattr(getattr(subject, "_reporting_context", None), "unavailable", False)
            for subject in (child, parent)
        ) or not same_reporter(child, parent):
            return None
        receiving = config if config.repo_name == ref.project else execution_spaces.project_record_config(parent)
        parent_repo = _receiving_repo(parent, receiving, retired=True)
        if parent_repo is None or Path(parent.worktree_path).name != parent.worktree_id:
            return None
        target = os.path.normcase(str(Path(parent.worktree_path).resolve()))
        if target in _registered_checkouts(Path(parent_repo.anchor).expanduser()):
            return None
        matching = 0
        settled = 0
        for candidate in parent.resources:
            parsed = tracking.parse_claim_ref(candidate.ref)
            if parsed is None:
                continue
            targets_child = (
                (parsed.is_qualified and (parsed.project, parsed.worktree_id) == (child.repo, child.worktree_id))
                or (not parsed.is_qualified and parent.repo == child.repo and parsed.worktree_id == child.worktree_id)
            )
            if not targets_child:
                continue
            matching += 1
            if (
                candidate.kind == "worktree"
                and not candidate.metadata_opaque and not candidate.has_producer
                and not candidate.handoff_bundle
                and parsed.is_qualified and not parsed.session
                and parsed.machine == ref.machine
                and candidate.state in {"released", "abandoned", "at-rest"}
            ):
                settled += 1
        return path if matching == 1 and settled == 1 else None
    except (AttributeError, KeyError, TypeError, OSError, ValueError, RuntimeError, cfg.yaml.YAMLError, git_ops.GitError):
        return None
