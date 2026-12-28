"""Source *related-repo* plugins from the control-plane ``related.yaml``.

agent-bridge owns the **related-repo** plugin lane: given a dispatch target's
workspace repo, it returns the plugins the control plane declares for that
related repo (the ``plugins:`` block of the entry in
``<anchor>/.agent-worktrees/related.yaml``), so a namespace resolver can fold
them into the dispatched agent's launch. An anchor's own entries win; the same
file shipped by a plugin active for the anchor only fills repos it omits.
This is distinct from a CodeSpace's own ``codespacePlugins`` (owned by
agent-codespaces).

agent-worktrees is not importable from the bridge daemon venv. The legacy
lane is a minimal, guarded YAML read of the committed files. The layered lane
(:func:`declared_related_plugins`, used by container, SSH and local Dev Box
preparation) first asks the agent-worktrees CLI for its grafted
``related list --json`` view, so plugin-contributed, canonical and
machine/knowledge layers are honored with agent-worktrees' own precedence.
Unavailable or unreadable sources fail safe to an empty result. A declared
``allow_missing`` that is not a boolean raises ``ValueError`` so a malformed
selection is refused rather than silently dropped.
"""

from __future__ import annotations

import itertools
import json
import logging
import os
import sys
from collections.abc import Callable
from contextvars import ContextVar
from functools import cache, wraps
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, ParamSpec, TypeVar

import yaml

from .config import load_config
from .transport import PluginRef

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

log = logging.getLogger("agent-bridge")

_AWT = ".agent-worktrees"  # marketplace-isolation: allow registry
_RELATED_REL = Path(_AWT) / "related.yaml"
_REPOS_YAML: Path | None = None

_P = ParamSpec("_P")
_T = TypeVar("_T")


class _PlanningObservation(NamedTuple):
    repos: Callable[[], dict[str, Any] | None]
    topologies: Callable[[], list[tuple[Path, list[Path]]]]


_PLAN: ContextVar[_PlanningObservation | None] = ContextVar("related_plugin_plan", default=None)


def _observe_plan(function: Callable[_P, _T]) -> Callable[_P, _T]:
    """Keep one lazy registry and topology observation across related lookup lanes."""
    @wraps(function)
    def observe(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        if _PLAN.get() is not None:
            return function(*args, **kwargs)
        token = _PLAN.set(_PlanningObservation(cache(_read_repos_yaml), cache(_topologies)))
        try:
            return function(*args, **kwargs)
        finally:
            _PLAN.reset(token)

    return observe


def _platform_keys() -> tuple[str, ...]:
    """Registry path keys to try for this platform, most-specific first."""
    if sys.platform == "win32":
        return ("windows",)
    # Linux / WSL share the posix path; try both spellings.
    return ("linux", "wsl")


def _load_yaml(path: Path) -> dict[str, Any] | None:
    try:
        if not path.is_file():
            return None
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _read_repos_yaml() -> dict[str, Any] | None:
    from ._plugin_provider_discovery import selected_worktrees_registry_dir

    try:
        override = os.environ.get("AGENT_WORKTREES_REPOS_YAML", "").strip()
        path = _REPOS_YAML or (
            Path(override).expanduser() if override
            else selected_worktrees_registry_dir() / "repos.yaml"
        )
    except (OSError, RuntimeError, ValueError):
        return None
    return _load_yaml(path)


def _load_repos_yaml() -> dict[str, Any] | None:
    observed = _PLAN.get()
    return observed.repos() if observed is not None else _read_repos_yaml()


def _plugin_roots(anchor: Path | None) -> list[Path]:
    """Live roots of plugins active for ``anchor`` (user scope only for ``None``).

    Same activation resolver as the launch path, so installed and local
    marketplace plugins both count. Sorted by source; indeterminate -> ``[]``.
    """
    try:
        from dropin_registry import ScanAuthority
        from plugin_activation import resolve_active_plugins

        from .local_launch_env import _copilot_home_from_env

        report = resolve_active_plugins(
            copilot_home=_copilot_home_from_env(dict(os.environ)),
            include_projects=False, project_root=anchor,
        )
        if report.authority is ScanAuthority.INDETERMINATE:
            return []
        active = report.active
        return list(dict.fromkeys(
            Path(selected.root) for source in sorted(active) for selected in active[source].live_roots
        ))
    except Exception:
        return []


def _registry_anchor(repo_name: str) -> Path | None:
    """Canonical on-disk anchor for a registered repo name, from repos.yaml."""
    data = _load_repos_yaml()
    if not data:
        return None
    repos = data.get("repos")
    entries = repos if isinstance(repos, dict) else data
    entry = entries.get(repo_name) if isinstance(entries, dict) else None
    if not isinstance(entry, dict):
        return None
    for key in _platform_keys():
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return Path(val.strip())
    return None


def _path_key(path: Path) -> str:
    """A path's resolved location (else its literal form), for de-duplication."""
    try:
        return str(Path(path).resolve())
    except OSError:
        return str(path)


def _unique(paths: Iterable[Path]) -> Iterator[Path]:
    """Yield each path once, keyed by :func:`_path_key`."""
    seen: set[str] = set()
    for path in paths:
        key = _path_key(path)
        if key not in seen:
            seen.add(key)
            yield path


def _is_dir(path: Path | None) -> bool:
    try:
        return path is not None and path.is_dir()
    except OSError:
        return False


def _has_related(path: Path) -> bool:
    try:
        return (Path(path) / _RELATED_REL).is_file()
    except OSError:
        return False


def _topologies() -> list[tuple[Path, list[Path]]]:
    """Each configured topology's project anchor with its external ``related.yaml`` directories.

    The anchor is the topology's existing ``source_repo``; else the Git checkout
    holding its ``machines_yaml`` (at any depth); else the registered repo
    (the selected Worktrees ``repos.yaml``) for the topology
    **name**, which also covers stale paths and external config directories;
    else the ``machines_yaml`` directory. That directory is a document root of
    the anchor when it is another directory shipping ``related.yaml`` (an
    adopted external repo). Topologies sharing an anchor merge, in config
    order. Fail-safe -> ``[]``.
    """
    from .local_cache_refresh import _checkout_root

    try:
        topologies = getattr(load_config(), "topologies", {}) or {}
    except Exception:
        topologies = {}

    def text(profile: object, field: str) -> str:
        value = getattr(profile, field, None)
        return value.strip() if isinstance(value, str) else ""

    by_anchor: dict[str, tuple[Path, list[Path]]] = {}
    for name, profile in topologies.items():
        source_repo, machines_yaml = text(profile, "source_repo"), text(profile, "machines_yaml")
        source = Path(source_repo).expanduser() if source_repo else None
        parent = Path(machines_yaml).expanduser().parent if machines_yaml else None
        anchor: Path | None = None
        try:
            if _is_dir(source):
                anchor = source
            elif parent is not None and _is_dir(parent) and ((repo := _checkout_root(parent)) / ".git").exists():
                anchor = repo
            elif _is_dir(registry := _registry_anchor(name)):
                anchor = registry
            elif _is_dir(parent):
                anchor = parent
        except OSError:
            continue
        if anchor is None:
            continue
        key = _path_key(anchor)
        _, docs = by_anchor.setdefault(key, (anchor, []))
        if parent is not None and _is_dir(parent) and _path_key(parent) != key and _has_related(parent):
            docs.append(parent)
    return [(root, list(_unique(docs))) for root, docs in by_anchor.values()]


def _observed_topologies() -> list[tuple[Path, list[Path]]]:
    observed = _PLAN.get()
    return observed.topologies() if observed is not None else _topologies()


@_observe_plan
def control_plane_anchors() -> list[Path]:
    """Existing project roots of the bridge's configured topologies, one per anchor (see :func:`_topologies`)."""
    return [anchor for anchor, _ in _observed_topologies()]


def _planning(anchors: Iterable[Path] | None) -> tuple[list[Path], list[Path]]:
    """Project roots for ``anchors`` (the configured anchors when ``None``) and their document roots.

    Document roots keep an explicit caller's leading root first, then every root
    or external ``machines_yaml`` directory shipping ``related.yaml`` (a
    topology's external directories ahead of its anchor), then the remaining
    roots. De-duplicated, order-preserving.
    """
    roots = list(_unique(control_plane_anchors() if anchors is None else anchors))
    if not roots:
        return [], []
    docs = {_path_key(anchor): ext for anchor, ext in _observed_topologies()}
    head = [roots[0]] if anchors is not None else []
    expanded = [path for root in roots for path in (*docs.get(_path_key(root), ()), root)]
    return roots, list(_unique((*head, *(path for path in expanded if _has_related(path)), *expanded)))


@_observe_plan
def related_planning_roots(anchors: Iterable[Path] | None = None) -> list[Path]:
    """Roots whose ``related.yaml`` and marketplace declarations a related lookup consults, in order."""
    return _planning(anchors)[1]


def _entry_repos(entry: dict[str, Any]) -> list[str]:
    """The venue repos an entry maps to (locus.codespace/container ``repo``)."""
    locus = entry.get("locus")
    if not isinstance(locus, dict):
        return []
    repos: list[str] = []
    for venue in ("codespace", "container"):
        v = locus.get(venue)
        if isinstance(v, dict):
            r = v.get("repo")
            if isinstance(r, str) and r.strip():
                repos.append(r.strip())
    return repos


def plugin_name(source: str) -> str:
    """The plugin name from a source (``name@marketplace`` -> ``name``)."""
    return (source or "").strip().partition("@")[0].strip()


def is_harness_plugin(source: str) -> bool:
    """True for a ``<reponame>-harness[-*]`` plugin.

    Harness plugins are central-harness-only (they let an orchestrator cross-talk
    with a repo remotely) and must NEVER be propagated to a repo's venue. See the
    control-plane AGENTS.md "Plugin Naming & Propagation Convention". This is the
    hard guard that keeps a mis-declaration from leaking a harness plugin onto a
    CodeSpace.
    """
    name = plugin_name(source)
    return name.endswith("-harness") or "-harness-" in name


def _parse_plugin_items(raw: object) -> list[PluginRef]:
    """Parse a related entry's ``plugins`` list into PluginRefs (tolerant).

    Drops any ``*-harness*`` plugin: those are central-harness-only and must not
    be side-loaded into a venue, even if mis-declared here.
    """
    if not isinstance(raw, list):
        return []
    seen: dict[str, PluginRef] = {}
    for item in raw:
        allow_missing = False
        if isinstance(item, str):
            source, enable = item.strip(), True
        elif isinstance(item, dict):
            source = str(item.get("source", "")).strip()
            enable = bool(item.get("enable", True))
            allow_missing = item.get("allow_missing", False)
            if not isinstance(allow_missing, bool):
                raise ValueError("Related plugin allow_missing must be a boolean")
        else:
            continue
        if not source:
            continue
        if is_harness_plugin(source):
            log.warning(
                "Refusing to propagate harness plugin '%s' to a venue "
                "(*-harness* plugins are central-harness-only)", source,
            )
            continue
        seen[source] = PluginRef(source=source, enable=enable, allow_missing=allow_missing)
    return list(seen.values())


def _registered_project(repository: str) -> str | None:
    from plugin_activation import normalize_remote

    def identity(remote: str) -> str:
        if remote.startswith(("network:", "filesystem:")):
            key = remote
        else:
            if "://" not in remote and ":" not in remote and remote.count("/") == 1:
                remote = f"https://github.com/{remote}"
            key = normalize_remote(remote) or ""
        return key.casefold() if key.startswith("network:github.com/") else key

    target = identity(repository)
    if not target.startswith("network:"):
        return None
    data = _load_repos_yaml() or {}
    entries = data.get("repos", data)
    if not isinstance(entries, dict):
        raise RuntimeError("Repository registry returned invalid project entries")
    matches = [
        name for name, entry in entries.items()
        if isinstance(name, str) and isinstance(entry, dict)
        and isinstance(entry.get("remote"), str) and identity(entry["remote"]) == target
    ]
    if len(matches) > 1:
        raise RuntimeError("SSH repository maps to multiple registered projects")
    return matches[0] if matches else None


@_observe_plan
def related_plugins_for_repo(
    repo: str | None, anchors: list[Path] | None = None, *, match_registered_remote: bool = False,
) -> list[PluginRef]:
    """Related-repo plugins the control plane side-loads for ``repo``.

    ``repo`` is a dispatched target's workspace repo (e.g.
    ``example-org/example-web-codespaces``) **or** a static-registry
    project/repo name (e.g. ``example-web``, for a local-loopback or SSH
    target with no separate CodeSpace/container workspace repo of its own).
    Matched (case-insensitive) against each related entry's
    ``locus.codespace.repo`` / ``locus.container.repo``, falling back to the
    entry's own registry key -- the project name itself, which is what a
    local/SSH static target's ``repo`` actually is. The first matching
    entry's ``plugins`` are returned. Fail-safe: unknown repo / missing files
    -> ``[]``. SSH CLI may additionally match a verified Git remote to its
    authoritative registered project key; an ambiguous mapping is refused.
    """
    if not repo:
        return []
    target = repo.strip().lower()
    project = _registered_project(repo.strip()) if match_registered_remote else None
    targets = {target, *([project.lower()] if project else [])}
    roots, doc_roots = _planning(anchors)
    # With no project root at all, user-scope active plugins still count;
    # external ``machines_yaml`` directories are documents only, never scopes.
    scopes: list[Path | None] = [*roots] if roots else [None]
    # Root documents first; each scope's plugins are scanned once, lazily.
    documents = (_load_yaml(root / _RELATED_REL) for root in itertools.chain(
        doc_roots, _unique(plugin for scope in scopes for plugin in _plugin_roots(scope)),
    ))
    for data in documents:
        refs = _document_plugins(data, targets, target)
        if refs is not None:
            return refs
    return []


def _document_plugins(
    data: dict[str, Any] | None, targets: set[str], target: str,
) -> list[PluginRef] | None:
    """The first matching entry's plugins in one ``related.yaml`` document; ``None`` without a match."""
    related = data.get("related") if data else None
    if not isinstance(related, dict):
        return None
    for key, entry in related.items():
        # A bare ``name:`` entry declares the repo with no plugins.
        if entry is None:
            entry = {}
        elif not isinstance(entry, dict):
            continue
        # YAML may deserialize an unquoted key as a non-string (int,
        # bool, etc.) -- a real registry key is always a string, so
        # skip a non-string key entirely rather than coercing it (which
        # could create an unintended match, e.g. a repo literally named
        # "42" matching an int key 42) while still avoiding the .lower()
        # crash that would otherwise drop every later entry's plugins.
        if isinstance(key, str) and key.lower() in targets:
            return _parse_plugin_items(entry.get("plugins"))
        if any(r.lower() == target for r in _entry_repos(entry)):
            return _parse_plugin_items(entry.get("plugins"))
    return None


_LAYERED_TIMEOUT_SECONDS = 60


def _read_layered_related(anchor: Path) -> list[dict[str, Any]] | None:
    """Grafted related entries for ``anchor`` from ``agent-worktrees related list``.

    ``None`` when the owner CLI is unavailable, refuses, times out, or returns
    no entry list. The owner's whole command tree is bounded, so a child that
    keeps the output pipes open cannot outlive the timeout.
    """
    try:
        from .provider_process import run_captured
        from .session_lifecycle_cli import _agent_worktrees_environment, _agent_worktrees_launch_prefix

        prefix = _agent_worktrees_launch_prefix()
        if not prefix:
            return None
        proc = run_captured(
            [*prefix, "related", "list", "--json", "--repo", str(anchor)],
            _LAYERED_TIMEOUT_SECONDS, errors="replace", env=_agent_worktrees_environment(),
        )
        if proc.returncode:
            log.warning("Layered related view unavailable (exit %s)", proc.returncode)
            return None
        rows = json.loads(proc.stdout).get("related")
    except Exception as exc:
        log.warning("Layered related view unavailable: %s", type(exc).__name__)
        return None
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else None


def _layered_entry(rows: list[dict[str, Any]], targets: set[str], target: str) -> dict[str, Any] | None:
    """The entry matching ``targets`` by name, else the first whose venue repo is ``target``."""
    for row in rows:
        name = row.get("name")
        if isinstance(name, str) and name.lower() in targets:
            return row
    return next((row for row in rows if any(r.lower() == target for r in _entry_repos(row))), None)


def _supported_view(rows: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    """``rows`` when the owner's view publishes ``plugins`` for every entry."""
    return rows if rows and all("plugins" in row for row in rows) else None


@_observe_plan
def declared_related_plugins(
    repo: str | None, anchors: Iterable[Path] | None = None,
    *, match_registered_remote: bool = False,
) -> list[PluginRef]:
    """Related-repo plugins for ``repo`` from each anchor's layered view, in order.

    A view that publishes ``plugins`` is authoritative for its anchor: the
    matching entry's selection is returned even when empty, and a view with no
    matching entry moves on to the next anchor. An anchor whose owner is
    unavailable or predates the ``plugins`` field uses its committed
    ``related.yaml``. Views that all miss the repo leave only documents they do
    not cover (a topology's external ``machines_yaml`` directory) to decide.
    When no layered view is available this is exactly
    :func:`related_plugins_for_repo`. ``[]`` when nothing matches.
    """
    anchors = None if anchors is None else list(anchors)
    selection = layered_related_selection(
        repo, anchors, match_registered_remote=match_registered_remote,
    )
    if selection is not None:
        return selection
    if match_registered_remote:
        return related_plugins_for_repo(repo, anchors=anchors, match_registered_remote=True)
    return related_plugins_for_repo(repo, anchors=anchors)


@_observe_plan
def layered_related_selection(
    repo: str | None, anchors: Iterable[Path] | None = None,
    *, match_registered_remote: bool = False,
) -> list[PluginRef] | None:
    """The selection a layered view decides for ``repo``; ``None`` leaves it to the committed lane.

    Anchors are read one at a time, and later anchors are not queried once one
    decides the selection.
    """
    if not repo:
        return None
    target = repo.strip().lower()
    project = _registered_project(repo.strip()) if match_registered_remote else None
    targets = {target, *([project.lower()] if project else [])}
    layered = False
    roots = _planning(anchors)[0]
    for anchor in roots:
        rows = _supported_view(_read_layered_related(anchor))
        if rows is None:
            refs = _document_plugins(_load_yaml(anchor / _RELATED_REL), targets, target)
            if refs is not None:
                return refs if layered else None
            continue
        layered = True
        entry = _layered_entry(rows, targets, target)
        if entry is not None:
            return _parse_plugin_items(entry["plugins"])
    if not layered:
        return None
    # The views are authoritative for their anchors' own layers, so a miss
    # consults only external topology documents, never the anchors' files.
    external = {_path_key(anchor): docs for anchor, docs in _observed_topologies()}
    for document in _unique(doc for root in roots for doc in external.get(_path_key(root), ())):
        refs = _document_plugins(_load_yaml(document / _RELATED_REL), targets, target)
        if refs is not None:
            return refs
    return []
