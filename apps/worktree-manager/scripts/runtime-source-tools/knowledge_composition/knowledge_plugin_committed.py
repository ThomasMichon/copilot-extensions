"""Read committed harness plugin settings and verify local marketplace aliases."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path, PureWindowsPath

from plugin_resolve.conventions import LOCAL_MARKETPLACE_SOURCE_KINDS, SETTINGS_RELS
from plugin_resolve.marketplace import Marketplace, load_marketplace, marketplace_manifest_path
from plugin_resolve.target import github_repository_slug

_GITHUB_SLUG = re.compile(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+")
_UNSET = object()


def read_harness_committed_marketplaces(repo_dir: Path) -> dict[str, dict[str, object]]:
    """Read only the harness's committed (non-local) marketplace declarations."""
    marketplaces: dict[str, dict[str, object]] = {}
    for rel in SETTINGS_RELS:
        if rel[-1] == "settings.local.json":
            continue
        path = repo_dir.joinpath(*rel)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        raw_marketplaces = data.get("extraKnownMarketplaces")
        if isinstance(raw_marketplaces, dict):
            for name, definition in raw_marketplaces.items():
                if isinstance(definition, dict):
                    marketplaces[name] = definition
    return marketplaces


def read_harness_committed_enabled(repo_dir: Path) -> dict[str, bool]:
    """Read only the harness's committed (non-local) enabledPlugins values."""
    enabled: dict[str, bool] = {}
    for rel in SETTINGS_RELS:
        if rel[-1] == "settings.local.json":
            continue
        path = repo_dir.joinpath(*rel)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        raw_enabled = data.get("enabledPlugins")
        if isinstance(raw_enabled, dict):
            for name, value in raw_enabled.items():
                if isinstance(name, str) and isinstance(value, bool):
                    enabled[name] = value
    return enabled


def same_json_value(left: object, right: object) -> bool:
    """Compare exact JSON values without equating booleans and numbers."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(same_json_value(left[key], right[key]) for key in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(same_json_value(a, b) for a, b in zip(left, right))
    return bool(left == right)


def is_local_marketplace(definition: dict[str, object]) -> bool:
    source = definition.get("source")
    if not isinstance(source, dict):
        return False
    kind = source.get("source")
    return isinstance(kind, str) and kind.strip() in LOCAL_MARKETPLACE_SOURCE_KINDS


def has_valid_plugins_list(marketplace_dir: Path) -> bool:
    """Reject malformed plugin lists that the catalog loader would skip."""
    manifest_path = marketplace_manifest_path(marketplace_dir)
    if manifest_path is None:
        return False
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    raw_plugins = data.get("plugins")
    if not isinstance(raw_plugins, list):
        return False
    return all(
        isinstance(item, dict)
        and isinstance(item.get("name"), str)
        and bool(item["name"].strip())
        for item in raw_plugins
    )


def _normalized_slug(value: object) -> str | None:
    if not isinstance(value, str) or not _GITHUB_SLUG.fullmatch(value):
        return None
    if any(segment in {".", ".."} for segment in value.split("/")):
        return None
    return value.lower()


def _url_slug(value: object) -> str | None:
    if not isinstance(value, str) or any(c in value for c in "\r\n\0"):
        return None
    return _normalized_slug(github_repository_slug(value))


def _checkout_origin_slug(harness: Path) -> str | None:
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    command = ["git", "-C", str(harness)]

    def run(*args: str) -> str | None:
        result = subprocess.run(
            [*command, *args], env=env, capture_output=True, encoding="utf-8",
            timeout=5, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),  # headless-guard: allow standalone knowledge_composition asset cannot import agent_procutil
        )
        return result.stdout if result.returncode == 0 else None

    try:
        root = run("rev-parse", "--path-format=absolute", "--show-toplevel")
        if not root or Path(root.rstrip("\r\n")).resolve(strict=True) != harness:
            return None
        # --local reads the common repo config in linked worktrees as well.
        urls = run("config", "--local", "--null", "--get-all", "remote.origin.url")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return None
    if not urls or not urls.endswith("\0"):
        return None
    slugs = {_url_slug(url) for url in urls[:-1].split("\0")}
    return next(iter(slugs)) if len(slugs) == 1 else None


def _remote_slug(source: dict[str, object]) -> str | None:
    kind = source.get("source")
    if kind == "github":
        return _normalized_slug(source.get("repo"))
    if kind in ("git", "url"):
        return _url_slug(source.get("url"))
    return None


def _remote_directory(harness: Path, raw_path: object) -> Path | None:
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    relative = PureWindowsPath(raw_path.strip())
    if relative.anchor or any(part.rstrip(" ") == ".." or ":" in part for part in relative.parts):
        return None
    try:
        return harness.joinpath(*relative.parts).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None


def _local_catalog(harness: Path, path: str, expected_name: str) -> Marketplace | None:
    try:
        mp_dir = (harness / path).resolve(strict=True)
        if not mp_dir.is_relative_to(harness):
            return None
        manifest_path = marketplace_manifest_path(mp_dir)
        if manifest_path is None or not manifest_path.resolve(strict=True).is_relative_to(harness):
            return None
        catalog = load_marketplace(mp_dir)
        if catalog is not None and catalog.name == expected_name and has_valid_plugins_list(mp_dir):
            return catalog
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def _has_remote_marketplace(repo_dir: Path) -> bool:
    for rel in SETTINGS_RELS:
        path = repo_dir.joinpath(*rel)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        raw = data.get("extraKnownMarketplaces")
        if not isinstance(raw, dict):
            continue
        for definition in raw.values():
            if isinstance(definition, dict):
                source = definition.get("source")
                if isinstance(source, dict) and _remote_slug(source) is not None:
                    return True
    return False


def prepare_checkout_origin(harness_path: str | Path, knowledge_path: str | Path) -> str | None:
    """Resolve the harness GitHub origin outside any shared overlay lock."""
    harness = Path(harness_path).resolve()
    knowledge = Path(knowledge_path).resolve()
    if not harness.is_dir() or not knowledge.is_dir():
        return None
    committed = read_harness_committed_marketplaces(harness)
    if not any(is_local_marketplace(definition) for definition in committed.values()):
        return None
    if not _has_remote_marketplace(knowledge):
        return None
    return _checkout_origin_slug(harness)


def self_marketplace_aliases(
    harness: Path,
    knowledge: dict[str, dict[str, object]],
    committed: dict[str, dict[str, object]],
    effective: dict[str, dict[str, object]],
    ledger_owned: set[str],
    *,
    origin_slug: object = _UNSET,
) -> tuple[set[str], dict[str, tuple[str, Marketplace]]]:
    """Return proven self-remotes and their uniquely verified local aliases."""
    local = {name: definition for name, definition in committed.items() if is_local_marketplace(definition)}
    if not local:
        return set(), {}
    remote = {
        name: source for name, definition in knowledge.items()
        if isinstance(source := definition.get("source"), dict) and _remote_slug(source) is not None
    }
    if not remote:
        return set(), {}
    origin = _checkout_origin_slug(harness) if origin_slug is _UNSET else (
        origin_slug if isinstance(origin_slug, str) else None
    )
    if origin is None:
        return set(), {}
    own = {name: source for name, source in remote.items() if _remote_slug(source) == origin}
    aliases: dict[str, tuple[str, Marketplace]] = {}
    ambiguous: set[str] = set()
    for local_name, definition in local.items():
        if local_name in ledger_owned or not same_json_value(effective.get(local_name), definition):
            continue
        source = definition["source"]
        assert isinstance(source, dict)
        expected = source.get("manifestName", local_name)
        path = source.get("path")
        if (
            not isinstance(expected, str)
            or not expected.strip()
            or not isinstance(path, str)
            or not path.strip()
        ):
            continue
        name = expected.strip() if "manifestName" in source else local_name
        remote_source = own.get(name)
        if remote_source is None or "ref" in remote_source or "sha" in remote_source:
            continue
        catalog = _local_catalog(harness, path.strip(), name)
        if catalog is None:
            continue
        if "path" in remote_source and _remote_directory(harness, remote_source["path"]) != catalog.root:
            continue
        if name in aliases:
            # Multiple verified registrations are not a basis for selecting one.
            aliases.pop(name)
            ambiguous.add(name)
        elif name not in ambiguous:
            aliases[name] = (local_name, catalog)
    return set(own), aliases
