"""Checkout discovery and healing rules for promoted-footprint overlays."""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import inspect
import json
import os
import sqlite3
import stat
import struct
import subprocess
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any, TypeVar

from plugin_resolve import PromotedMarketplaceOverride
from plugin_resolve.promoted_override import MAIN_MARKETPLACE_DIR_NAME

from . import config as cfg
from . import config_cache, git_ops, inrepo_config_source, installer, repos, tracking
from .local_marketplace_redirects import append_git_exclude_rule as append_git_exclude_rule

_TERMINAL_STATUSES = frozenset({"finalizing", "complete", "completed", "finalized", "archived"})
_MANAGED_REPO_CLASSES = frozenset({"worktree", "knowledge"})
_DEFAULT_UPSTREAM_GITHUB_REPO = "thomasmichon/copilot-extensions"
_DEFAULT_UPSTREAM_HTTPS_URL = "https://github.com/thomasmichon/copilot-extensions"
_GITIGNORE_PROBE_RELPATHS = (
    Path(".gitignore"),
    Path(".github") / ".gitignore",
    Path(".github") / "copilot" / ".gitignore",
)


def _is_link_or_reparse(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return bool(stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400)


_MAX_GIT_INDEX_BYTES = 32 * 1024 * 1024


def resolve_git_dir(checkout: Path) -> Path | None:
    """Resolve a checkout's per-worktree Git dir in pure Python without spawning ``git``."""
    marker = checkout / ".git"
    if not os.path.lexists(marker) or _is_link_or_reparse(marker):
        return None
    try:
        if marker.is_dir():
            git_dir = marker
        elif marker.is_file():
            text = marker.read_text(encoding="utf-8")
            if not text.startswith("gitdir:"):
                return None
            target = Path(text[len("gitdir:"):].strip())
            git_dir = target if target.is_absolute() else (checkout / target)
        else:
            return None
        resolved = git_dir.resolve()
        return resolved if resolved.is_dir() else None
    except (OSError, UnicodeError):
        return None


def resolve_git_common_dir(checkout: Path) -> Path | None:
    """Resolve a checkout's Git common dir in pure Python without spawning ``git``."""
    git_dir = resolve_git_dir(checkout)
    if git_dir is None:
        return None
    try:
        commondir_file = git_dir / "commondir"
        if commondir_file.is_file() and not _is_link_or_reparse(commondir_file):
            rel_common = commondir_file.read_text(encoding="utf-8").strip()
            common_dir = Path(rel_common) if Path(rel_common).is_absolute() else (git_dir / rel_common)
        else:
            common_dir = git_dir
        resolved = common_dir.resolve()
        return resolved if resolved.is_dir() else None
    except (OSError, UnicodeError):
        return None


def git_index_confirms_untracked(checkout: Path, rel_posix: str) -> bool:
    """Return True only when a validated DIRC v2/v3 index proves ``rel_posix`` is untracked (fail-closed)."""
    git_dir = resolve_git_dir(checkout)
    if git_dir is None:
        return False
    common_dir = resolve_git_common_dir(checkout) or git_dir
    for directory in {git_dir, common_dir}:
        try:
            if any(name.startswith("sharedindex.") for name in os.listdir(directory)):
                return False
        except OSError:
            return False
    index_path = git_dir / "index"
    if _is_link_or_reparse(index_path):
        return False
    try:
        info = index_path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size < 32 or info.st_size > _MAX_GIT_INDEX_BYTES:
            return False
        data = index_path.read_bytes()
    except OSError:
        return False
    if len(data) < 32:
        return False
    magic, version, count = struct.unpack(">4sII", data[:12])
    if magic != b"DIRC" or version not in (2, 3):
        return False
    # Verify trailing SHA-1 (20 B) or SHA-256 (32 B) checksum so truncated/corrupt indexes fail closed.
    if hashlib.sha1(data[:-20]).digest() == data[-20:]:
        payload_end, oid_len = len(data) - 20, 20
    elif len(data) >= 44 and hashlib.sha256(data[:-32]).digest() == data[-32:]:
        payload_end, oid_len = len(data) - 32, 32
    else:
        return False
    fixed_hdr = 40 + oid_len + 2  # 10*4-byte stat fields + oid + 2-byte flags (62 for SHA-1, 74 for SHA-256)
    normalized = rel_posix.lower()
    descendant_prefix = normalized + "/"
    parts = normalized.split("/")
    blocked = {normalized, *("/".join(parts[:depth]) + "/" for depth in range(1, len(parts)))}
    offset = 12
    for _ in range(count):
        entry_start = offset
        if offset + fixed_hdr > payload_end:
            return False
        flags = struct.unpack(">H", data[offset + fixed_hdr - 2 : offset + fixed_hdr])[0]
        offset += fixed_hdr
        if flags & 0x4000:
            if version != 3 or offset + 2 > payload_end:
                return False
            ext_flags = struct.unpack(">H", data[offset : offset + 2])[0]
            if ext_flags & ~0x6000:
                return False
            offset += 2
        nul = data.find(b"\x00", offset, payload_end)
        if nul < 0:
            return False
        name_len = flags & 0x0FFF
        actual_len = nul - offset
        if (actual_len < 0x0FFF) if name_len == 0x0FFF else (actual_len != name_len):
            return False
        try:
            entry_path = data[offset:nul].decode("utf-8", errors="strict").lower()
        except UnicodeDecodeError:
            return False
        if entry_path in blocked or entry_path.startswith(descendant_prefix):
            return False
        # DIRC v2/v3 pads each entry with 1..8 NUL bytes to an 8-byte boundary from entry_start.
        entry_len = (nul - entry_start) + 1
        pad = (8 - (entry_len % 8)) % 8
        next_offset = entry_start + entry_len + pad
        if next_offset > payload_end or any(data[nul:next_offset]):
            return False
        offset = next_offset
    # Validate extension headers after entries; per gitformat-index, only extensions
    # starting with 'A'-'Z' are optional; all other signatures (e.g. 'link', 'sdir',
    # unknown mandatory extensions) must fail closed to authoritative git ls-files.
    while offset < payload_end:
        if offset + 8 > payload_end:
            return False
        sig = data[offset : offset + 4]
        ext_size = struct.unpack(">I", data[offset + 4 : offset + 8])[0]
        if not (0x41 <= sig[0] <= 0x5A):
            return False
        offset += 8 + ext_size
        if offset > payload_end:
            return False
    return offset == payload_end


def git_exclude_has_rule(checkout: Path, rule: str) -> bool:
    """Fast pure-Python check whether ``rule`` is effective in ``<common_dir>/info/exclude``."""
    if not os.path.lexists(checkout / ".git"):
        return True
    common_dir = resolve_git_common_dir(checkout)
    if common_dir is None:
        return False
    try:
        exclude_path = common_dir / "info" / "exclude"
        if not exclude_path.is_file() or _is_link_or_reparse(exclude_path):
            return False
        has_rule = False
        for raw_line in exclude_path.read_text(encoding="utf-8-sig").splitlines():
            if raw_line.lstrip().startswith("!"):
                return False
            if raw_line == rule:
                has_rule = True
        return has_rule
    except (OSError, UnicodeError):
        return False


def gitignore_has_negation(checkout: Path) -> bool:
    """Return True if any ``.gitignore`` along ``.github/copilot/`` has a ``!`` negation."""
    for rel in _GITIGNORE_PROBE_RELPATHS:
        candidate = checkout / rel
        if not os.path.lexists(candidate):
            continue
        if _is_link_or_reparse(candidate) or not candidate.is_file():
            return True
        try:
            for line in candidate.read_text(encoding="utf-8-sig", errors="replace").splitlines():
                if line.lstrip().startswith("!"):
                    return True
        except OSError:
            return True
    return False


_CONFIG_CACHE_LOCK = threading.Lock()
_CONFIG_INFLIGHT: dict[tuple[int, str], threading.Event] = {}


@contextlib.contextmanager
def snapshot_reuse() -> Iterator[None]:
    """Reuse committed-config snapshots and memoized configs across per-project probes."""
    with config_cache.cached_load_config_scope():
        if inrepo_config_source._shared_snapshots.get() is not None:
            yield
            return
        token = inrepo_config_source._shared_snapshots.set({})
        try:
            yield
        finally:
            inrepo_config_source._shared_snapshots.reset(token)


def load_config_cached(repo_name: str, cache: dict[str, cfg.Config | None]) -> cfg.Config | None:
    """Load one project's ``config.yaml`` at most once per discovery pass."""
    inflight_key = (id(cache), repo_name)
    while True:
        with _CONFIG_CACHE_LOCK:
            if repo_name in cache:
                return cache[repo_name]
            waiter = _CONFIG_INFLIGHT.get(inflight_key)
            if waiter is None:
                event = threading.Event()
                _CONFIG_INFLIGHT[inflight_key] = event
                break
        waiter.wait()

    deadline_token = (
        inrepo_config_source._shared_deadline.set(
            time.monotonic() + inrepo_config_source._RESOLUTION_BUDGET
        )
        if (
            inrepo_config_source._shared_snapshots.get() is not None
            and inrepo_config_source._shared_deadline.get() is None
        )
        else None
    )
    loaded: cfg.Config | None = None
    try:
        params = inspect.signature(cfg.load_config).parameters
        extra_kw: dict[str, Any] = {}
        if "include_control_plane_related_pr" in params:
            extra_kw["include_control_plane_related_pr"] = False
        if "include_knowledge_preferences" in params:
            extra_kw["include_knowledge_preferences"] = False
        loaded = cfg.load_config(
            cfg.project_dir(repo_name) / "config.yaml", project=repo_name, **extra_kw,
        )
    except Exception:
        loaded = None
    finally:
        if deadline_token is not None:
            inrepo_config_source._shared_deadline.reset(deadline_token)
        with _CONFIG_CACHE_LOCK:
            result = cache.setdefault(repo_name, loaded)
            _CONFIG_INFLIGHT.pop(inflight_key, None)
            event.set()
    return result


def is_default_upstream_marketplace_entry(current: Any) -> bool:
    """True when ``current`` is the default unpinned upstream GitHub or legacy HTTPS entry."""
    if not isinstance(current, dict) or set(current) != {"source"}:
        return False
    source = current.get("source")
    if not isinstance(source, dict):
        return False
    kind = source.get("source")
    if kind == "github":
        repo = source.get("repo")
        return (
            set(source) <= {"source", "repo", "ref"}
            and source.get("ref") in (None, "")
            and isinstance(repo, str)
            and repo.strip().strip("/").casefold().removesuffix(".git") == _DEFAULT_UPSTREAM_GITHUB_REPO
        )
    if kind in ("git", "url"):
        url = source.get("url")
        if (
            set(source) <= {"source", "url", "ref"}
            and source.get("ref") in (None, "")
            and isinstance(url, str)
            and "@" not in url
        ):
            normalized = url.strip().rstrip("/")
            if normalized.lower().endswith(".git"):
                normalized = normalized[:-4]
            return normalized.casefold() == _DEFAULT_UPSTREAM_HTTPS_URL
    return False


def is_healable_footprint_marketplace_entry(
    current: Any,
    override: PromotedMarketplaceOverride,
    *,
    had_prior_ledger: bool = False,
    suite_root: Path | None = None,
) -> bool:
    """True when ``current`` is a default/footprint entry safe to reconcile to ``override``."""
    if is_default_upstream_marketplace_entry(current):
        return True
    if not isinstance(current, dict) or set(current) != {"source"}:
        return False
    source = current.get("source")
    if not isinstance(source, dict) or source.get("source") != "directory":
        return False
    raw_path = source.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return False
    try:
        current_path = Path(raw_path.strip()).expanduser().resolve(strict=False)
        footprint_root = override.footprint_root.resolve(strict=False)
        desired_market = override.marketplace_dir.resolve(strict=False)
    except OSError:
        return False
    if suite_root is not None:
        try:
            main_mp = (suite_root / MAIN_MARKETPLACE_DIR_NAME).resolve(strict=False)
        except OSError:
            main_mp = None
        if main_mp is not None and current_path == main_mp:
            return True
    if not current_path.is_relative_to(footprint_root):
        return False
    if had_prior_ledger or not current_path.is_dir():
        return True
    return not desired_market.is_relative_to(footprint_root / "generations")


def list_live_git_worktrees(anchor: Path) -> list[Path]:
    """Return every live, non-bare, non-prunable checkout reported by ``git worktree list``."""
    is_git_root = os.path.lexists(anchor / ".git") or (
        (anchor / "HEAD").is_file() and (anchor / "objects").is_dir()
    )
    if not is_git_root:
        return []
    try:
        result = git_ops.git(
            "worktree", "list", "--porcelain", "-z",
            cwd=anchor, isolated_repository=True, input_data=b"",
            timeout=10, kill_tree=True, check=False,
        )
    except (git_ops.GitError, subprocess.TimeoutExpired, OSError):
        return []
    if result.returncode != 0:
        return []
    tokens = os.fsdecode(result.stdout).split("\0")
    discovered: list[Path] = []
    wt_path: str | None = None
    is_bare = False
    is_prunable = False

    def _flush() -> None:
        nonlocal wt_path, is_bare, is_prunable
        if wt_path and not is_bare and not is_prunable:
            candidate = Path(wt_path)
            if candidate.is_dir():
                discovered.append(candidate)
        wt_path = None
        is_bare = False
        is_prunable = False

    for token in tokens:
        if token == "":
            _flush()
        elif token.startswith("worktree "):
            wt_path = token[len("worktree "):]
        elif token == "bare":
            is_bare = True
        elif token == "prunable" or token.startswith("prunable "):
            is_prunable = True
    _flush()
    return discovered


def is_local_admitted_record(record: tracking.WorktreeRecord, config: cfg.Config) -> bool:
    """Validate native execution-space ownership before acting on a tracking record."""
    if record.status in _TERMINAL_STATUSES:
        return False
    if not record.worktree_path:
        return False
    from . import execution_spaces, retained_checkout

    try:
        execution_spaces.require_record_mutation(record, config)
    except execution_spaces.ExecutionSpaceError:
        return False
    if retained_checkout.is_local(record, config):
        return True
    actual = cfg.detect_platform()
    if record.platform != actual or config.platform != actual:
        return False
    try:
        local = execution_spaces.require_owner_identity(record.execution_machine, config)
    except execution_spaces.ExecutionSpaceError:
        if record.machine_identity is not None and record._reporting_context is None:
            return False
        local = False
    if local:
        return True
    from .legacy_wsl_record_locality import resolve_legacy_wsl_owner_ref

    ref = tracking.parse_claim_ref(
        tracking.format_claim_ref(record.execution_machine, record.repo, record.worktree_id),
    )
    return ref is not None and resolve_legacy_wsl_owner_ref(ref, config) is not None


def resolve_local_pair_worktree(
    record: tracking.WorktreeRecord,
    *,
    config_cache: dict[str, cfg.Config | None] | None = None,
) -> Path | None:
    """Resolve ``record``'s paired companion worktree path if it is locally admitted."""
    if record.pair_kind != "worktree" or not record.pair_ref:
        return None
    claim = tracking.parse_claim_ref(record.pair_ref)
    if claim is None or not claim.project:
        return None
    pair_repo, pair_wt_id = claim.project, claim.worktree_id
    try:
        pair_record_path = cfg.tracking_dir(pair_repo) / f"{pair_wt_id}.yaml"
        if not pair_record_path.is_file():
            return None
        pair_record = tracking.load_record(pair_record_path)
        pair_config = (
            load_config_cached(pair_repo, config_cache)
            if config_cache is not None
            else cfg.load_config(cfg.project_dir(pair_repo) / "config.yaml", project=pair_repo)
        )
        if pair_config is None or not is_local_admitted_record(pair_record, pair_config):
            return None
        pair_path = Path(pair_record.worktree_path).expanduser().resolve()
        return pair_path if pair_path.is_dir() else None
    except Exception:
        return None


def _pair_worktree_key_if_present(
    record: tracking.WorktreeRecord,
    normalize_key: Callable[[Path], str],
) -> tuple[bool, str | None]:
    """Return ``(has_pair_ref, normalized_pair_path)`` without loading config or running Git."""
    if record.pair_kind != "worktree" or not record.pair_ref:
        return False, None
    claim = tracking.parse_claim_ref(record.pair_ref)
    if claim is None or not claim.project:
        return False, None
    try:
        pair_record_path = cfg.tracking_dir(claim.project) / f"{claim.worktree_id}.yaml"
        if not pair_record_path.is_file():
            return True, None
        pair_record = tracking.load_record(pair_record_path)
        if not pair_record.worktree_path:
            return True, None
        pair_path = Path(pair_record.worktree_path).expanduser()
        if not pair_path.is_dir():
            return True, None
        return True, normalize_key(pair_path.resolve())
    except Exception:
        return True, None


_T = TypeVar("_T")
_R = TypeVar("_R")


def run_parallel_ordered(
    items: list[_T], fn: Callable[[_T], _R], *, max_workers: int = 4,
    on_heartbeat: Callable[[int], Any] | None = None, heartbeat_interval: float = 15.0,
) -> list[_R]:
    if not items:
        return []
    last_hb = time.monotonic()

    def _hb(done: int) -> None:
        nonlocal last_hb
        if on_heartbeat is not None and time.monotonic() - last_hb >= heartbeat_interval:
            on_heartbeat(done); last_hb = time.monotonic()

    if len(items) == 1 or max_workers <= 1:
        out: list[_R] = []
        for idx, item in enumerate(items, 1):
            _hb(idx - 1); out.append(fn(item)); _hb(idx)
        return out
    ordered: list[Any] = [None] * len(items)
    workers, completed, nxt = min(max_workers, len(items)), 0, 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        flight: dict[Future[_R], int] = {}
        while nxt < len(items) or flight:
            while nxt < len(items) and len(flight) < workers * 2:
                flight[pool.submit(contextvars.copy_context().run, fn, items[nxt])] = nxt; nxt += 1
            done, _ = wait(flight, timeout=max(0.05, heartbeat_interval - (time.monotonic() - last_hb)), return_when=FIRST_COMPLETED)
            for fut in done:
                ordered[flight.pop(fut)] = fut.result(); completed += 1
            _hb(completed)
    return ordered


def _is_live_projection_row(row: dict[str, Any]) -> bool:
    return bool(
        row.get("session_lock_live") is True
        or row.get("session_bound_live") is True
        or row.get("session_bridge_live") is True
        or row.get("session_ahp_live") is True
        or row.get("mux_session") is True
        or row.get("mux_attached") is True
        or row.get("live_session_ids")
        or row.get("mux_observation_unavailable") is True
        or row.get("session_lock_observation_unavailable") is True
        or ("session_lock_live" in row and row.get("session_lock_live") is None)
    )


def read_live_projection_worktrees(
    repo_names: Iterable[str], *, max_age_s: float = 86400.0,
) -> tuple[set[str], list[tuple[str, str, Path]]] | None:
    wanted = {n for n in repo_names if n}
    if not wanted:
        return None
    try:
        from . import app_footprint
        db_path = app_footprint.projection_path(installer.install_dir())
        if _is_link_or_reparse(db_path) or not db_path.is_file():
            return None
        now, covered, live = time.time(), set(), []
        with contextlib.closing(sqlite3.connect(app_footprint.sqlite_file_uri(db_path, "mode=ro"), uri=True, timeout=0.5)) as conn:
            for proj, obs in conn.execute("SELECT project, observed_at FROM worktrees_projection_head WHERE schema_version IN (1, 2)"):
                if proj in wanted and isinstance(obs, (int, float)) and not isinstance(obs, bool) and now - obs <= max_age_s:
                    covered.add(proj)
            if not covered:
                return None
            for proj, wid, raw in conn.execute("SELECT project, worktree_id, payload FROM worktrees_projection_row"):
                if proj not in covered or not isinstance(wid, str) or not isinstance(raw, str):
                    continue
                row = json.loads(raw)
                if not isinstance(row, dict) or row.get("status") in _TERMINAL_STATUSES or not _is_live_projection_row(row):
                    continue
                rp = row.get("path") or row.get("worktree_path")
                if isinstance(rp, str) and rp and (p := Path(rp).expanduser()).is_dir():
                    live.append((proj, wid, p))
        return covered, live
    except Exception:
        return None


def collect_managed_checkouts(
    *,
    anchors: bool,
    worktrees: bool,
    retiring: bool,
    ledger_file: Path,
    load_ledger: Callable[[Path], dict[str, dict[str, Any]]],
    normalize_key: Callable[[Path], str],
    list_worktrees: Callable[[Path], list[Path]] = list_live_git_worktrees,
    active_only: bool = False,
) -> tuple[list[Path], list[str]]:
    """Collect deduplicated admitted anchor/worktree paths plus stale ledger keys to prune."""
    candidates: dict[str, Path] = {}

    def _add(raw: str | Path | None) -> None:
        if not raw:
            return
        try:
            resolved = Path(raw).expanduser().resolve()
        except OSError:
            return
        candidates.setdefault(normalize_key(resolved), resolved)

    try:
        projects = installer.read_projects_registry(strict=False).get("projects", {})
        project_entries = projects if isinstance(projects, dict) else {}
    except Exception:
        project_entries = {}

    project_anchors: dict[str, Path] = {}
    anchor_repos: dict[str, set[str]] = {}
    tracked_repo_names: list[str] = []
    seen_repo_names: set[str] = set()

    def _record_repo_name(name: str) -> None:
        if name and name not in seen_repo_names:
            seen_repo_names.add(name)
            tracked_repo_names.append(name)

    def _record_anchor(raw: str | Path | None, repo_name: str = "") -> None:
        if not raw:
            return
        try:
            resolved = Path(raw).expanduser().resolve()
        except OSError:
            return
        key = normalize_key(resolved)
        project_anchors.setdefault(key, resolved)
        if repo_name:
            anchor_repos.setdefault(key, set()).add(repo_name)

    loaded_configs: dict[str, cfg.Config | None] = {}
    with snapshot_reuse():
        for project_name, meta in project_entries.items():
            _record_repo_name(project_name)
            anchor = meta.get("anchor") if isinstance(meta, dict) else None
            if isinstance(anchor, str) and anchor:
                _record_anchor(anchor, project_name)
            else:
                try:
                    _entry, root = repos.resolve_registered_repo(project_name)
                    _record_anchor(root, project_name)
                except Exception:
                    pass
            project_config = load_config_cached(project_name, loaded_configs)
            knowledge_name = getattr(project_config, "knowledge_repo", None) if project_config else None
            if isinstance(knowledge_name, str) and knowledge_name:
                _record_repo_name(knowledge_name)
                try:
                    _k_entry, k_root = repos.resolve_registered_repo(knowledge_name)
                    _record_anchor(k_root, knowledge_name)
                except Exception:
                    pass

        try:
            registered_repos = repos.list_repos(strict=False)
        except Exception:
            registered_repos = []
        for entry in registered_repos:
            if entry.repo_class not in _MANAGED_REPO_CLASSES:
                continue
            _record_repo_name(entry.name)
            local_root = entry.local_path()
            if local_root:
                _record_anchor(local_root, entry.name)

        if anchors:
            for anchor_path in project_anchors.values():
                _add(anchor_path)

        if worktrees:
            covered_repos: set[str] = set()
            if active_only and not retiring:
                proj_live = read_live_projection_worktrees(tracked_repo_names)
                if proj_live is not None:
                    covered_repos, live_rows = proj_live
                    for proj_name, wid, _wt_path in live_rows:
                        rec_file = cfg.tracking_dir(proj_name) / f"{wid}.yaml"
                        if not rec_file.is_file():
                            continue
                        try:
                            record = tracking.load_record(rec_file)
                        except Exception:
                            continue
                        if record.status in _TERMINAL_STATUSES or not record.worktree_path:
                            continue
                        repo_config = load_config_cached(proj_name, loaded_configs)
                        if repo_config is None or not is_local_admitted_record(record, repo_config):
                            continue
                        _add(record.worktree_path)
                        pair_path = resolve_local_pair_worktree(record, config_cache=loaded_configs)
                        if pair_path is not None:
                            _add(pair_path)

            live_anchors = [
                (k, p) for k, p in project_anchors.items()
                if p.is_dir() and not (covered_repos and anchor_repos.get(k) and anchor_repos[k] <= covered_repos)
            ]
            listed_groups = run_parallel_ordered([p for _k, p in live_anchors], list_worktrees, max_workers=4)
            for (anchor_key, _anchor_path), group in zip(live_anchors, listed_groups):
                for wt_path in group:
                    if not anchors and normalize_key(wt_path) == anchor_key:
                        continue
                    _add(wt_path)

            candidate_keys = set(candidates)

            def _scan_repo_records(repo_name: str) -> list[Path | str]:
                found: list[Path | str] = []
                try:
                    records = tracking.list_records(cfg.tracking_dir(repo_name), copy_records=False)
                except Exception:
                    return found
                if not records:
                    return found
                repo_config: cfg.Config | None = None
                config_loaded = False
                for record in records:
                    if record.status in _TERMINAL_STATUSES or not record.worktree_path:
                        continue
                    has_pair, pair_key = _pair_worktree_key_if_present(record, normalize_key)
                    pair_missing_from_candidates = bool(has_pair and pair_key is not None and pair_key not in candidate_keys)
                    rec_path = Path(record.worktree_path).expanduser()
                    if not rec_path.is_dir() and not pair_missing_from_candidates:
                        continue
                    try:
                        rec_key = normalize_key(rec_path.resolve())
                    except OSError:
                        rec_key = ""
                    if rec_key and rec_key in candidate_keys and not pair_missing_from_candidates:
                        continue
                    if not config_loaded:
                        repo_config = load_config_cached(repo_name, loaded_configs)
                        config_loaded = True
                    if repo_config is None:
                        continue
                    if not is_local_admitted_record(record, repo_config):
                        continue
                    found.append(record.worktree_path)
                    pair_path = resolve_local_pair_worktree(record, config_cache=loaded_configs)
                    if pair_path is not None:
                        found.append(pair_path)
                return found

            uncovered_repos = [rn for rn in tracked_repo_names if rn not in covered_repos]
            for scanned_group in run_parallel_ordered(uncovered_repos, _scan_repo_records, max_workers=4):
                for raw_path in scanned_group:
                    _add(raw_path)

    stale_keys: list[str] = []
    if ledger_file.is_file():
        try:
            with tracking._RecordLock(ledger_file, timeout=10.0, require_sidecar=True):
                entries = load_ledger(ledger_file)
            for key, entry_record in entries.items():
                raw_checkout = entry_record.get("checkout") if isinstance(entry_record, dict) else None
                if isinstance(raw_checkout, str) and raw_checkout:
                    path = Path(raw_checkout)
                    if not path.is_dir():
                        stale_keys.append(key)
                    elif retiring and anchors and worktrees:
                        _add(path)
        except Exception:
            pass

    existing = [path for path in candidates.values() if path.is_dir()]
    return existing, stale_keys


_PendingLedgerWrites = dict[str, tuple[dict[str, Any] | None, dict[str, Any] | None]]
_SyncOneResult = tuple[dict[str, Any] | None, dict[str, str] | None, _PendingLedgerWrites | None]


def run_overlay_sync_batch(
    targets: list[Path],
    *,
    sync_one: Callable[[Path, _PendingLedgerWrites | None], dict[str, Any]],
    error_types: tuple[type[BaseException], ...],
    use_parallel: bool,
    capture_ledger: bool,
    batch_trust: bool,
    on_heartbeat: Callable[[int, int], Any],
    max_workers: int = 8,
    heartbeat_interval: float = 15.0,
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, str]],
    list[tuple[int, str]],
    _PendingLedgerWrites | None,
]:
    """Run per-checkout overlay sync across *targets*, optionally in a bounded worker pool."""
    pending_ledger_writes: _PendingLedgerWrites | None = {} if capture_ledger else None
    results: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    trust_indices: list[tuple[int, str]] = []
    total_targets = len(targets)

    def _worker(target: Path) -> _SyncOneResult:
        lp: _PendingLedgerWrites | None = {} if capture_ledger else None
        try:
            return sync_one(target, lp), None, lp
        except error_types as exc:
            return None, {"checkout": str(target), "error": str(exc)}, lp

    ordered = run_parallel_ordered(
        targets, _worker,
        max_workers=max_workers if use_parallel else 1,
        on_heartbeat=lambda done: on_heartbeat(done, total_targets),
        heartbeat_interval=heartbeat_interval,
    )
    for sync_item, sync_err, local_pending in ordered:
        if pending_ledger_writes is not None and local_pending:
            pending_ledger_writes.update(local_pending)
        if sync_item is not None:
            results.append(sync_item)
            if batch_trust and sync_item.get("action") in {"stamped", "updated", "unchanged"}:
                trust_indices.append((len(results) - 1, str(sync_item["checkout"])))
        if sync_err is not None:
            errors.append(sync_err)
    return results, errors, trust_indices, pending_ledger_writes

