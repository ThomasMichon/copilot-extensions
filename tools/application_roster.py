"""The application roster of a source tree: which applications it declares and their closure.

Shared by the conformance harness and the footprint producer, so both name the same
applications, map them to the same producer components and compose the same
first-party dependency closure.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
from pathlib import Path
import sys
from typing import Any

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

SOURCE_SCHEMA = "copilot-extensions.application-source"


@dataclass(frozen=True)
class Source:
    app: str
    directory: str
    component: str


def component_name(directory: str) -> str:
    """The producer's ``--component`` name for an application source directory."""
    parts = directory.split("/")
    return f"{parts[1]}-service" if len(parts) == 2 and parts[0] == "services" else parts[-1]


def discover(repo: Path) -> dict[str, Source]:
    found: dict[str, Source] = {}
    for pattern in ("*/application-source.json", "*/*/application-source.json"):
        for path in sorted(repo.glob(pattern)):
            directory = path.parent.relative_to(repo).as_posix()
            if directory.split("/")[0] in {"apps", "tools"}:
                continue
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if (
                isinstance(record, dict) and record.get("schema") == SOURCE_SCHEMA
                and isinstance(record.get("name"), str)
            ):
                found[record["name"]] = Source(record["name"], directory, component_name(directory))
    return found


def _table(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def application_closure(tree: Path, apps: Sequence[str], sources: Mapping[str, Source]) -> list[str]:
    """The selected applications plus every first-party application they depend on.

    The producer resolves a dependency that is not a composed first-party project from the
    package registry, where an unrelated distribution can share a first-party name, so a
    subset composition must include its first-party application dependencies.
    """
    from packaging.requirements import InvalidRequirement, Requirement
    from packaging.utils import canonicalize_name

    by_distribution: dict[str, str] = {}
    by_component = {source.component: source.app for source in sources.values()}
    metadata: dict[str, dict[str, Any]] = {}
    for source in sources.values():
        try:
            data = tomllib.loads((tree / source.directory / "pyproject.toml").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        metadata[source.app] = data
        name = _table(data.get("project")).get("name")
        if isinstance(name, str):
            by_distribution[canonicalize_name(name)] = source.app
    result = list(dict.fromkeys(apps))
    pending: list[tuple[str, frozenset[str]]] = [(app, frozenset()) for app in result]
    seen: set[tuple[str, frozenset[str]]] = set(pending)
    while pending:
        app, extras = pending.pop()
        data = metadata.get(app, {})
        project = _table(data.get("project"))
        texts = [text for text in project.get("dependencies") or [] if isinstance(text, str)]
        for extra, values in _table(project.get("optional-dependencies")).items():
            if canonicalize_name(extra) in extras and isinstance(values, list):
                texts.extend(text for text in values if isinstance(text, str))
        settings = _table(_table(data.get("tool")).get("copilot-extensions"))
        associations = {
            canonicalize_name(name): by_component.get(selector.removeprefix("standalone:"))
            for name, selector in _table(settings.get("application-sources")).items()
            if isinstance(selector, str)
        }
        for text in texts:
            try:
                requirement = Requirement(text)
            except InvalidRequirement:
                continue
            name = canonicalize_name(requirement.name)
            target = associations[name] if name in associations else by_distribution.get(name)
            if target is None:
                continue
            key = (target, frozenset(canonicalize_name(extra) for extra in requirement.extras))
            if target not in result:
                result.append(target)
            if key not in seen:
                seen.add(key)
                pending.append(key)
    return result


def components(tree: Path, apps: Sequence[str]) -> tuple[str, ...]:
    """Producer components for ``apps`` and their first-party closure, in closure order."""
    sources = discover(tree)
    unknown = [app for app in apps if app not in sources]
    if unknown:
        raise ValueError(f"source tree {tree} declares no application(s) {unknown}")
    return tuple(sources[app].component for app in application_closure(tree, apps, sources))
