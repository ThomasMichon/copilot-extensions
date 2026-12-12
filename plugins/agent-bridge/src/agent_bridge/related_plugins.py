"""Source *related-repo* plugins from the control-plane ``related.yaml``.

agent-bridge owns the **related-repo** plugin lane: given a dispatch target's
workspace repo, it returns the plugins the control plane declares for that
related repo (the ``plugins:`` block of the entry in
``<anchor>/.agent-worktrees/related.yaml``), so a namespace resolver can fold
them into the dispatched agent's launch. An anchor's own entries win; the same
file shipped by a plugin active for the anchor only fills repos it omits.
This is distinct from a CodeSpace's own ``codespacePlugins`` (owned by
agent-codespaces).

Kept **dependency-free of agent-worktrees** (which is not installed in the
bridge daemon venv): a minimal, guarded YAML read of the same committed files.
Every function fails safe -- any error yields an empty result, never an
exception into the dispatch path.
"""

from __future__ import annotations

import itertools
import logging
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from .config import load_config
from .transport import PluginRef

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

log = logging.getLogger("agent-bridge")

_AWT = ".agent-worktrees"  # marketplace-isolation: allow registry
_RELATED_REL = Path(_AWT) / "related.yaml"
_REPOS_YAML = Path(f"~/{_AWT}/repos.yaml").expanduser()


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
    data = _load_yaml(_REPOS_YAML)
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


def _topology_anchor(name: str, profile: object) -> Path | None:
    """The one existing project root a topology names, most authoritative first.

    Its recorded ``source_repo``; else the Git checkout holding its
    ``machines_yaml`` (at any depth), or that file's directory when it ships
    its own ``related.yaml``; else the registered repo (agent-worktrees
    ``~/.agent-worktrees/repos.yaml``) for the topology **name**, which also
    covers stale paths and external config directories; else the file's own
    directory.
    """
    from .local_cache_refresh import _checkout_root

    def text(field: str) -> str:
        value = getattr(profile, field, None)
        return value.strip() if isinstance(value, str) else ""

    def is_dir(path: Path | None) -> bool:
        try:
            return path is not None and path.is_dir()
        except OSError:
            return False

    source_repo = text("source_repo")
    if source_repo and is_dir(Path(source_repo)):
        return Path(source_repo)
    machines_yaml = text("machines_yaml")
    parent = Path(machines_yaml).parent if machines_yaml else None
    if parent is not None and is_dir(parent):
        try:
            repo = _checkout_root(parent)
            if (repo / ".git").exists():
                return repo
            if (parent / _RELATED_REL).is_file():
                return parent
        except OSError:
            pass
    registry = _registry_anchor(name)
    if is_dir(registry):
        return registry
    return parent if is_dir(parent) else None


def control_plane_anchors() -> list[Path]:
    """Existing project roots of the bridge's configured topologies.

    At most one per topology (see :func:`_topology_anchor`); whether it
    declares ``related.yaml`` is left to :func:`related_plugins_for_repo`.
    De-duplicated, order-preserving. Fail-safe -> ``[]``.
    """
    try:
        cfg = load_config()
        topologies = getattr(cfg, "topologies", {}) or {}
    except Exception:
        topologies = {}

    return list(_unique(
        anchor for name, profile in topologies.items()
        if (anchor := _topology_anchor(name, profile)) is not None
    ))


def _topology_document_roots_by_anchor() -> dict[str, list[Path]]:
    """Each topology anchor's key -> directories beside its ``machines_yaml`` with ``related.yaml``.

    An adopted topology records the adopting repo as ``source_repo`` while its
    ``machines_yaml`` lives in a bound external repo whose related entries still
    apply. Every anchor has an entry, possibly empty. Fail-safe -> ``{}``.
    """
    from .local_cache_refresh import _checkout_root

    try:
        topologies = getattr(load_config(), "topologies", {}) or {}
    except Exception:
        topologies = {}

    documents: dict[str, list[Path]] = {}
    for name, profile in topologies.items():
        anchor = _topology_anchor(name, profile)
        if anchor is None:
            continue
        found = documents.setdefault(_path_key(anchor), [])
        machines_yaml = getattr(profile, "machines_yaml", None)
        if not (isinstance(machines_yaml, str) and machines_yaml.strip()):
            continue
        parent = Path(machines_yaml.strip()).expanduser().parent
        try:
            if parent.is_dir():
                found.extend(
                    candidate for candidate in (parent, _checkout_root(parent))
                    if (candidate / _RELATED_REL).is_file()
                )
        except OSError:
            pass
    return documents


def _has_related(path: Path) -> bool:
    try:
        return (Path(path) / _RELATED_REL).is_file()
    except OSError:
        return False


def related_planning_roots(anchors: Iterable[Path] | None = None) -> list[Path]:
    """Roots whose ``related.yaml`` and marketplace declarations a related lookup consults.

    When ``anchors`` is supplied, the leading caller root (and any non-configured
    root) stays ahead of its topology's external ``machines_yaml`` directories;
    configured topology roots (all roots when ``anchors is None``, or trailing
    configured anchors) place ``related.yaml`` roots (external ``machines_yaml``
    directories and anchors shipping their own) ahead of document-less anchors.
    De-duplicated, order-preserving.
    """
    if anchors is None:
        explicit: list[Path] = []
        implicit = list(_unique(control_plane_anchors()))
    else:
        roots = list(_unique(anchors))
        if not roots:
            return []
        configured_keys = {_path_key(root) for root in control_plane_anchors()}
        explicit = [
            root for index, root in enumerate(roots)
            if index == 0 or _path_key(root) not in configured_keys
        ]
        explicit_keys = {_path_key(root) for root in explicit}
        implicit = [root for root in roots if _path_key(root) not in explicit_keys]
    if not explicit and not implicit:
        return []
    documents = _topology_document_roots_by_anchor()
    doc_roots: list[Path] = []
    for root in explicit:
        doc_roots.extend(documents.get(_path_key(root), ()))
    for root in implicit:
        doc_roots.extend(documents.get(_path_key(root), ()))
        if _has_related(root):
            doc_roots.append(root)
    return list(_unique((*explicit, *doc_roots, *implicit)))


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
    data = _load_yaml(_REPOS_YAML) or {}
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
    roots = list(_unique(control_plane_anchors() if anchors is None else anchors))
    doc_roots = related_planning_roots(anchors)
    # With no project root at all, user-scope active plugins still count;
    # external ``machines_yaml`` directories are documents only, never scopes.
    scopes: list[Path | None] = [*roots] if roots else [None]
    # Root documents first; each scope's plugins are scanned once, lazily.
    documents = (_load_yaml(Path(root) / _RELATED_REL) for root in itertools.chain(
        doc_roots, _unique(plugin for scope in scopes for plugin in _plugin_roots(scope)),
    ))
    for data in documents:
        if not data:
            continue
        related = data.get("related")
        if not isinstance(related, dict):
            continue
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
    return []
