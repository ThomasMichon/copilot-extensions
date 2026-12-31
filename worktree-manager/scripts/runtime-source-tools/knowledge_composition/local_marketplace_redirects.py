"""Marketplace redirects for Worktrees and Manager."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, TypeGuard

from plugin_resolve.marketplace import load_marketplace, marketplace_manifest_path

from .knowledge_plugin_committed import has_valid_plugins_list

REGISTRY_DIR = "local-marketplaces.d"
POLICY_REL = Path(".copilot-extensions", "agent-worktrees", "marketplace-redirects.yaml")
_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_REPO = re.compile(r"[a-zA-Z0-9._-]+/[a-zA-Z0-9._-]+")
_SETTINGS_LOCAL = ".github/copilot/settings.local.json"
_EXCLUDE_RULE = "/" + _SETTINGS_LOCAL
_REPARSE_POINT = 0x400
_Stamp = tuple[int, ...] | None
_git_safety: dict[Path, tuple[tuple[Path, ...], tuple[_Stamp, ...]]] = {}


class MarketplaceRedirectError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class LocalMarketplace:
    directory: Path
    metadata: dict[str, Any]
    catalog_name: str


@dataclass(frozen=True)
class Redirect:
    id: str
    repo: str
    local_source_id: str
    compose_to_paired_harness: bool
    on_missing: str


class LocalMarketplaceResolver:
    """Resolve each source once per operation."""

    def __init__(self, suite_root: Path) -> None:
        self._suite_root = suite_root
        self._targets: dict[str, LocalMarketplace | MarketplaceRedirectError] = {}

    def resolve(self, rule: Redirect, alias: str) -> tuple[dict[str, Any] | None, dict[str, str] | None]:
        target_id = rule.local_source_id
        if target_id not in self._targets:
            try:
                self._targets[target_id] = load_local_marketplace(self._suite_root, target_id)
            except MarketplaceRedirectError as exc:
                self._targets[target_id] = exc
        target = self._targets[target_id]
        if isinstance(target, MarketplaceRedirectError):
            return None, {
                "code": target.code, "message": str(target), "redirect_id": rule.id,
                "local_source_id": target_id, "alias": alias, "on_missing": rule.on_missing,
            }
        source = {"source": "directory", "path": str(target.directory)}
        if target.catalog_name != alias:
            source["manifestName"] = target.catalog_name
        return {"source": source}, None


def _is_id(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _is_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _ordinary(path: Path, expected: Callable[[int], bool]) -> None:
    info = path.lstat()
    if not expected(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
    ):
        raise ValueError(f"{path} must be an ordinary filesystem entry")


def _unique_json(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def load_local_marketplace(suite_root: Path, source_id: str) -> LocalMarketplace:
    if not _is_id(source_id):
        raise MarketplaceRedirectError("invalid_local_source", f"Invalid local source ID: {source_id!r}")
    registry = suite_root / REGISTRY_DIR
    drop_in = registry / f"{source_id}.json"
    try:
        _ordinary(registry, stat.S_ISDIR)
        resolved_registry = registry.resolve(strict=True)
        copilot = (Path.home() / ".copilot").resolve()
        if resolved_registry.is_relative_to(copilot) or any(
            os.path.lexists(parent / ".git") for parent in (resolved_registry, *resolved_registry.parents)
        ):
            raise ValueError("the registry must be outside Copilot state and Git checkouts")
        _ordinary(drop_in, stat.S_ISREG)
        data = json.loads(drop_in.read_text(encoding="utf-8"), object_pairs_hook=_unique_json)
    except FileNotFoundError as exc:
        raise MarketplaceRedirectError("missing_local_source", f"Local source {source_id!r} is not registered") from exc
    except (OSError, RuntimeError, ValueError) as exc:
        raise MarketplaceRedirectError("invalid_local_source", f"Cannot read local source {source_id!r}: {exc}") from exc

    try:
        if not isinstance(data, dict):
            raise ValueError("expected a JSON object")
        if type(data.get("schemaVersion")) is not int or data["schemaVersion"] != 1:
            raise ValueError("expected schemaVersion: 1")
        if data.get("id") != drop_in.stem:
            raise ValueError("id must match the filename stem")
        owner = data.get("owner")
        if not isinstance(owner, dict) or not all(_is_text(owner.get(key)) for key in ("installer", "suiteId")):
            raise ValueError("expected owner.installer and owner.suiteId")
        updated_at = data.get("updatedAt")
        if not isinstance(updated_at, str) or datetime.fromisoformat(updated_at).utcoffset() is None:
            raise ValueError("expected a timezone-qualified updatedAt timestamp")
        raw_path = data.get("path")
        if not isinstance(raw_path, str) or not Path(raw_path).is_absolute():
            raise ValueError("path must be absolute")
        directory = Path(raw_path).resolve(strict=True)
        manifest = marketplace_manifest_path(directory)
        if not directory.is_dir() or manifest is None or not manifest.is_file():
            raise ValueError("path must contain a supported marketplace.json manifest")
        catalog = load_marketplace(directory)
        if catalog is None or not has_valid_plugins_list(directory):
            raise ValueError("the selected marketplace.json catalog is malformed")
    except (OSError, RuntimeError, ValueError) as exc:
        raise MarketplaceRedirectError("invalid_local_source", f"Invalid local source {source_id!r}: {exc}") from exc
    return LocalMarketplace(directory, data, catalog.name)


def load_redirect_policy(
    checkout: Path,
    read_yaml: Callable[[Path], Any] | None,
) -> dict[str, Redirect]:
    """Index portable rules by GitHub repository."""
    path = checkout / POLICY_REL
    try:
        path.lstat()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise MarketplaceRedirectError("invalid_redirect_policy", f"Cannot read {path}: {exc}") from exc
    try:
        _ordinary(path, stat.S_ISREG)
        if read_yaml is None:
            raise ValueError("no YAML reader is available")
        data = read_yaml(path)
        if not isinstance(data, dict) or type(data.get("schema_version")) is not int or data["schema_version"] != 1:
            raise ValueError("expected schema_version: 1")
        if not isinstance(data.get("redirects"), list):
            raise ValueError("expected a redirects list")

        rules: dict[str, Redirect] = {}
        ids: set[str] = set()
        for index, row in enumerate(data["redirects"], 1):
            if not isinstance(row, dict):
                raise ValueError(f"redirect {index}: expected a mapping")
            rule_id = row.get("id")
            match, target = row.get("match"), row.get("target")
            repo = match.get("repo") if isinstance(match, dict) and match.get("source") == "github" else None
            source_id = target.get("local_source_id") if isinstance(target, dict) else None
            if not _is_id(rule_id) or not _is_id(source_id):
                raise ValueError(f"redirect {index}: expected valid id and target.local_source_id")
            if not isinstance(repo, str) or not _REPO.fullmatch(repo):
                raise ValueError(f"redirect {rule_id!r}: expected a GitHub owner/repo match")
            mode = row.get("mode", "rewrite-existing")
            compose = row.get("compose_to_paired_harness", True)
            on_missing = row.get("on_missing", "preserve-remote")
            if mode != "rewrite-existing" or type(compose) is not bool or on_missing not in ("preserve-remote", "fail"):
                raise ValueError(f"redirect {rule_id!r}: unsupported mode, composition, or missing-source policy")
            repo = repo.lower()
            if rule_id in ids or repo in rules:
                raise ValueError(f"redirect {rule_id!r}: rule IDs and matched repositories must be unique")
            ids.add(rule_id)
            rules[repo] = Redirect(rule_id, repo, source_id, compose, on_missing)
    except (OSError, RuntimeError, ValueError) as exc:
        raise MarketplaceRedirectError("invalid_redirect_policy", f"Invalid redirect policy {path}: {exc}") from exc
    return rules


def matching_redirect(definition: dict[str, Any], rules: Mapping[str, Redirect]) -> Redirect | None:
    if not rules:
        return None
    source = definition.get("source")
    if (
        not isinstance(source, dict)
        or source.get("source") != "github"
        or any(pin in layer for layer in (source, definition) for pin in ("sha", "ref"))
    ):
        return None
    repo = source.get("repo")
    return rules.get(repo.lower()) if isinstance(repo, str) else None


def _stamp(path: Path) -> _Stamp:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)) or (
        getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
    ):
        raise ValueError(f"nonordinary Git evidence: {path}")
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _stamps(paths: tuple[Path, ...]) -> tuple[_Stamp, ...] | None:
    try:
        for path in paths:
            _stamp(path.parent)
        return tuple(_stamp(path) for path in paths)
    except (OSError, ValueError):
        return None


def ensure_composed_settings_safe(checkout: Path, *, require_ignored: bool) -> None:
    if not os.path.lexists(checkout / ".git"):
        return
    cached = _git_safety.get(checkout)
    if cached is not None and _stamps(cached[0]) == cached[1]:
        return
    _git_safety.pop(checkout, None)
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}

    def git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(checkout), *args], env=env, encoding="utf-8",
            capture_output=True, timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),  # headless-guard: allow standalone knowledge_composition asset
        )

    try:
        paths: tuple[Path, ...] = ()
        before: tuple[_Stamp, ...] | None = None
        if require_ignored:
            dirs = git("rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir", "--shared-index-path")
            locations = dirs.stdout.splitlines()
            if dirs.returncode != 0 or len(locations) not in (2, 3):
                raise ValueError("cannot locate the Git directories")
            git_dir, common = map(Path, locations[:2])
            if not git_dir.is_absolute() or not common.is_absolute():
                raise ValueError("Git directories are not absolute")
            exclude = common / "info" / "exclude"
            # A split index also depends on a shared index; do not cache it.
            if len(locations) == 2:
                paths = (checkout / ".git", git_dir / "commondir", git_dir / "index",
                         checkout / ".gitignore", checkout / ".github" / ".gitignore",
                         checkout / ".github" / "copilot" / ".gitignore", exclude)
                before = _stamps(paths)
        if git("ls-files", "--error-unmatch", "--", _SETTINGS_LOCAL).returncode != 1:
            raise ValueError(f"{_SETTINGS_LOCAL} must be untracked")
        if not require_ignored:
            return
        ignored = git("check-ignore", "-q", "--", _SETTINGS_LOCAL).returncode
        if ignored == 1:
            append_git_exclude_rule(common, _EXCLUDE_RULE, ValueError)
            if before is not None:
                after = _stamps(paths)
                before = after if after is not None and before[:-1] == after[:-1] else None
            if git("check-ignore", "-q", "--", _SETTINGS_LOCAL).returncode != 0:
                raise ValueError(f"{_SETTINGS_LOCAL} must be ignored")
        elif ignored != 0:
            raise ValueError(f"cannot check Git ignore state for {_SETTINGS_LOCAL}")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise MarketplaceRedirectError("unsafe_settings_path", str(exc)) from exc

    # Do not rely on global excludes, or cache a result that may hinge on negation.
    if before is not None:
        try:
            if any(stamp is not None and stamp[3] > 65536 for stamp in before[3:]):
                return
            ignores = [path.read_text(encoding="utf-8-sig").splitlines() if stamp else []
                       for path, stamp in zip(paths[3:], before[3:])]
            local_rule = _EXCLUDE_RULE in ignores[-1] and not any(
                line.lstrip().startswith("!") for lines in ignores for line in lines
            )
        except (OSError, UnicodeError):
            local_rule = False
        if local_rule and _stamps(paths) == before:
            if len(_git_safety) >= 256:
                _git_safety.clear()
            _git_safety[checkout] = paths, before


def append_git_exclude_rule(common_dir: Path, rule: str, error_cls: type[Exception]) -> None:
    """Append a rule without following links."""
    info_dir = common_dir / "info"
    exclude_path = info_dir / "exclude"
    for candidate, expected in ((common_dir, stat.S_ISDIR), (info_dir, stat.S_ISDIR), (exclude_path, stat.S_ISREG)):
        try:
            _ordinary(candidate, expected)
        except FileNotFoundError:
            continue
        except ValueError as exc:
            raise error_cls(str(exc)) from exc
    info_dir.mkdir(parents=True, exist_ok=True)
    existing_text = exclude_path.read_text(encoding="utf-8") if exclude_path.is_file() else ""
    if rule not in (line.strip() for line in existing_text.splitlines()):
        prefix = "" if not existing_text or existing_text.endswith("\n") else "\n"
        with exclude_path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(f"{prefix}{rule}\n")
