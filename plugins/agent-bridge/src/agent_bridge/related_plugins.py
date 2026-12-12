"""Source *related-repo* plugins from the control-plane ``related.yaml``.

agent-bridge owns the **related-repo** plugin lane: given a dispatch target's
workspace repo, it returns the plugins the control plane declares for that
related repo (the ``plugins:`` block of the entry in the anchor's
``related.yaml``), so a namespace resolver can fold them into the dispatched
agent's launch. An anchor's own entries win; a ``related.yaml`` shipped by a
plugin active for the anchor only fills repos the anchor omits.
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
from typing import Any

import yaml

from .config import load_config
from .transport import PluginRef

log = logging.getLogger("agent-bridge")

_AWT = ".agent-worktrees"  # marketplace-isolation: allow registry
# Canonical location first, then the legacy one.
_RELATED_RELS = (
    Path(".copilot-extensions") / "agent-worktrees" / "related.yaml", Path(_AWT) / "related.yaml",
)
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


def _related_doc(root: Path) -> dict[str, Any] | None:
    """The first ``related.yaml`` document under ``root`` (canonical first)."""
    for rel in _RELATED_RELS:
        data = _load_yaml(root / rel)
        if data is not None:
            return data
    return None


def _has_related(root: Path) -> bool:
    return any((root / rel).is_file() for rel in _RELATED_RELS)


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


def control_plane_anchors() -> list[Path]:
    """Anchors with their own ``related.yaml`` or an active plugin shipping one.

    Derived from the bridge's configured **topologies**: for each topology, try
    the ``machines_yaml``'s parent directory; if that worktree is gone (a stale
    config path), fall back to resolving the topology **name** via the
    agent-worktrees repos registry (``~/.agent-worktrees/repos.yaml``) to its
    canonical anchor. De-duplicated, order-preserving. Fail-safe -> ``[]``.
    """
    anchors: list[Path] = []
    seen: set[str] = set()

    def _add(anchor: Path | None) -> None:
        if anchor is None:
            return
        try:
            if _has_related(anchor) or (anchor.is_dir() and any(map(_has_related, _plugin_roots(anchor)))):
                key = str(anchor.resolve())
                if key not in seen:
                    seen.add(key)
                    anchors.append(anchor)
        except OSError:
            pass

    try:
        cfg = load_config()
        topologies = getattr(cfg, "topologies", {}) or {}
    except Exception:
        topologies = {}

    for name, profile in topologies.items():
        machines_yaml = getattr(profile, "machines_yaml", None)
        if machines_yaml:
            _add(Path(machines_yaml).parent)
        # Fall back to the canonical anchor for the topology's repo name, which
        # survives the stale-worktree case that a machines_yaml path can hit.
        _add(_registry_anchor(name))

    return anchors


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
    roots = anchors if anchors is not None else control_plane_anchors()
    # With no anchor at all, user-scope active plugins still count.
    scopes: list[Path | None] = [*roots] if roots else [None]
    documents = itertools.chain(
        map(_related_doc, roots),
        (_related_doc(plugin) for scope in scopes for plugin in _plugin_roots(scope)),
    )
    for data in documents:
        if not data:
            continue
        related = data.get("related")
        if not isinstance(related, dict):
            continue
        for key, entry in related.items():
            if not isinstance(entry, dict):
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
