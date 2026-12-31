"""Locate in-repo bridge declarations.

In-repo bridge declarations live with the plugin's other repository-owned
configuration under ``.copilot-extensions/agent-mcp/agents/``. The
``.github/agents/`` location is deprecated and still read as a fallback.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence
from pathlib import Path

from .home import default_home_dir

REPO_BRIDGES_DIR = Path(".copilot-extensions") / "agent-mcp" / "agents"
LEGACY_REPO_BRIDGES_DIR = Path(".github") / "agents"
_REPORTED_NOTICES: set[str] = set()


def _report_notice(notice: str) -> None:
    """Write a configuration notice to stderr once per process.

    Stdout may carry the MCP protocol, so notices never go there.
    """
    if notice in _REPORTED_NOTICES:
        return
    _REPORTED_NOTICES.add(notice)
    print(f"[agent-mcp] {notice}", file=sys.stderr)


def _repository_bridge_locations(path: Path) -> tuple[Path, Path, bool] | None:
    """Return ``(canonical, legacy, named_legacy)`` for an in-repo bridge path."""
    if path.suffix.casefold() not in {".yaml", ".yml", ".json"}:
        return None
    parent = path.parent
    if parent.name != "agents":
        return None
    if parent.parent.name == LEGACY_REPO_BRIDGES_DIR.parts[0]:
        root, named_legacy = parent.parent.parent, True
    elif (parent.parent.name == REPO_BRIDGES_DIR.parts[1]
          and parent.parent.parent.name == REPO_BRIDGES_DIR.parts[0]):
        root, named_legacy = parent.parent.parent.parent, False
    else:
        return None
    return root / REPO_BRIDGES_DIR / path.name, root / LEGACY_REPO_BRIDGES_DIR / path.name, named_legacy


def select_repository_bridge(path: Path) -> Path:
    """Prefer the canonical in-repo bridge location over the legacy one.

    A path outside both in-repo locations is returned unchanged.
    """
    locations = _repository_bridge_locations(path)
    if locations is None:
        return path
    canonical, legacy, named_legacy = locations
    canonical_name = (REPO_BRIDGES_DIR / path.name).as_posix()
    legacy_name = (LEGACY_REPO_BRIDGES_DIR / path.name).as_posix()
    if os.path.lexists(canonical):
        if named_legacy:
            _report_notice(f"deprecated --config {legacy_name}; using {canonical_name}")
        return canonical
    if os.path.lexists(legacy):
        _report_notice(f"deprecated {legacy_name}; move it to {canonical_name}")
        return legacy
    return path


def _is_user_global_bridge(path: Path) -> bool:
    """True when ``path`` lives under user-global MCP or installed-plugin roots."""
    resolved = path.resolve()
    home = default_home_dir().resolve()
    if resolved.is_relative_to(home):
        return True
    copilot_home = Path(os.environ.get("COPILOT_HOME", Path.home() / ".copilot")).resolve()
    installed = copilot_home / "installed-plugins"
    if resolved.is_relative_to(installed):
        return True
    return False


def _find_git_repo_root(start: Path) -> Path | None:
    """Walk upward from ``start`` to find an enclosing repository checkout root."""
    directory = start if start.is_dir() else start.parent
    for candidate in (directory, *directory.parents):
        if os.path.lexists(candidate / ".git"):
            return candidate
    return None


def detect_owner_repo(
    source_path: Path | None,
    *,
    explicit_owner: str | None = None,
    repository_root: Path | None = None,
) -> tuple[str | None, Path | None]:
    """Return ``(owner_repo, owner_repo_root)`` for a bridge declaration.

    Repo-originated declarations (explicit ``owner_repo``, in-repo bridge paths
    under ``.copilot-extensions/agent-mcp/agents/`` or ``.github/agents/``, or
    bridge files inside a git checkout) retain their owning repository context.
    Machine-hoisted declarations (e.g. under ``~/.agent-mcp/bridges/`` or
    copied installed plugins without an explicit ``owner_repo``) return
    ``(None, None)``.
    """
    if explicit_owner is not None:
        clean = explicit_owner.strip()
        if not clean:
            return None, None
        root: Path | None = None
        if source_path is not None:
            locations = _repository_bridge_locations(source_path)
            if locations is not None:
                root = locations[0].parent.parent.parent.parent.resolve()
            else:
                found = _find_git_repo_root(source_path.resolve())
                if found is not None:
                    root = found.resolve()
        if root is None and repository_root is not None:
            root = repository_root.resolve()
        return clean, root

    if source_path is None:
        return None, None

    resolved = source_path.resolve()
    if _is_user_global_bridge(resolved):
        return None, None

    locations = _repository_bridge_locations(resolved)
    if locations is not None:
        repo_root = locations[0].parent.parent.parent.parent.resolve()
        return repo_root.name, repo_root

    git_root = _find_git_repo_root(resolved)
    if git_root is not None:
        return git_root.name, git_root.resolve()
    return None, None


def parse_owner_repo(
    data: dict[str, object],
    source_path: Path | None,
) -> tuple[str | None, Path | None]:
    """Validate optional ``owner_repo`` and resolve ``(owner_repo, owner_repo_root)``."""
    from .config import ConfigError

    raw_owner = data.get("owner_repo")
    explicit_owner: str | None = None
    if raw_owner is not None:
        if not isinstance(raw_owner, str) or not raw_owner.strip() or any(
            ch in raw_owner for ch in ("/", "\\", "\0")
        ):
            raise ConfigError("owner_repo must be a non-empty repository name without path separators")
        explicit_owner = raw_owner.strip()
    return detect_owner_repo(source_path, explicit_owner=explicit_owner)


def live_marketplace_roots(repository_root: Path | None = None) -> list[Path]:
    """Return directory marketplace roots declared by the nearest workspace."""
    import json as _json

    workspace = repository_root if repository_root is not None else Path.cwd()
    for root in (workspace, *workspace.parents):
        settings = root / ".github" / "copilot" / "settings.json"
        if not settings.is_file():
            continue
        try:
            data = _json.loads(settings.read_text(encoding="utf-8"))
        except (OSError, _json.JSONDecodeError):
            return []
        marketplaces = data.get("extraKnownMarketplaces")
        if not isinstance(marketplaces, dict):
            return []
        found: list[Path] = []
        for entry in marketplaces.values():
            source = entry.get("source") if isinstance(entry, dict) else None
            if not isinstance(source, dict) or source.get("source") != "directory":
                continue
            raw_path = source.get("path")
            if not isinstance(raw_path, str) or not raw_path:
                continue
            path = Path(raw_path).expanduser()
            found.append((root / path).resolve() if not path.is_absolute() else path)
        return found
    return []


def per_repo_adapter_name(bridge_name: str, owner_repo: str | None) -> str:
    """Namespace an adapter name by owning repository to permit per-repo duplication."""
    if not owner_repo:
        return bridge_name
    return f"{owner_repo}--{bridge_name}"


def discover_repository_bridges(repo_roots: Sequence[Path]) -> list[tuple[str, str, Path]]:
    """Discover all in-repo bridge declarations across multiple repositories.

    Unlike global name-keyed discovery, this preserves duplicate bridge names
    across distinct repositories so each repository retains its own adapter and
    context. Returns ``(owner_repo, bridge_name, path)`` tuples.
    """
    from .config import normalize_bridge_name

    results: list[tuple[str, str, Path]] = []
    for raw_root in repo_roots:
        root = Path(raw_root).resolve()
        if not root.is_dir():
            continue
        owner = root.name
        seen_names: set[str] = set()
        for rel_dir in (REPO_BRIDGES_DIR, LEGACY_REPO_BRIDGES_DIR):
            directory = root / rel_dir
            if not directory.is_dir():
                continue
            for ext in (".yaml", ".yml", ".json"):
                for path in sorted(directory.glob(f"*{ext}")):
                    stem = normalize_bridge_name(path.name)
                    if stem in seen_names:
                        continue
                    seen_names.add(stem)
                    results.append((owner, stem, path.resolve()))
    return results
