"""Adopter-commit inputs to the canonical application producer.

An adopter repository is not this suite: its projects are named only by its committed root
declaration, its provenance comes from the remote that its admitted ref tracks, and process
ownership while acquiring its dependencies comes from the producer, never from the adopter.
"""
from __future__ import annotations

from contextlib import AbstractContextManager, nullcontext
import importlib.util
from pathlib import Path
import sys
from types import ModuleType
from typing import Any, Protocol, cast
from urllib.parse import urlsplit

import prepare_runtime_source as preparation
import source_preparation_process as preparation_process

# Adopter sources inventory only their selected root-declared projects, never the suite layout.
DECLARED_INVENTORY = "declared"


class _NormalizedSource(Protocol):
    @property
    def kind(self) -> str: ...
    @property
    def canonical(self) -> str: ...
    @property
    def ref(self) -> str: ...


class _Normalizer(Protocol):
    def normalize_source(self, descriptor: dict[str, Any]) -> _NormalizedSource: ...


def repository_source(
    repository: Path, descriptor: dict[str, Any] | None, *, deadline: float,
    remote: str | None = "origin",
) -> dict[str, Any] | None:
    """Normalize an explicit descriptor, or derive one from the selected configured remote."""
    if descriptor is None:
        names = preparation._git(repository, "remote", deadline=deadline).splitlines()
        if remote is None or remote not in names:
            return None
        url = preparation._git(repository, "remote", "get-url", "--", remote, deadline=deadline)
        if url.startswith("git@") and ":" in url:
            host, path = url[4:].split(":", 1)
            url = "ssh://git@" + host + "/" + path
        parsed = urlsplit(url)
        if (
            parsed.password or parsed.username and not (
                parsed.scheme == "ssh" and parsed.username == "git"
            ) or parsed.query or parsed.fragment
        ):
            raise ValueError("installation source repository must not contain credentials or query data")
        descriptor = {
            "source": "github" if parsed.hostname == "github.com" else "git",
            "url": url,
        }
    if not isinstance(descriptor, dict):
        raise ValueError("installation source requires an existing source descriptor object")
    name = "_local_install_source_provenance"
    spec = importlib.util.spec_from_file_location(
        name,
        Path(__file__).resolve().parents[1] / "libs" / "installation-context" / "installation_context.py",
    )
    if spec is None or spec.loader is None:
        raise ValueError("installation source provenance normalizer is unavailable")
    primitive = importlib.util.module_from_spec(spec)
    sys.modules[name] = primitive
    spec.loader.exec_module(primitive)
    normalized = cast(_Normalizer, primitive).normalize_source(descriptor)
    return {"kind": normalized.kind, "canonical": normalized.canonical, "ref": normalized.ref}


def adopter_remote(repository: Path, ref: str, *, deadline: float) -> str | None:
    """The configured remote whose remote-tracking namespace holds ``ref``; Git keeps these disjoint."""
    names = preparation._git(repository, "remote", deadline=deadline).splitlines()
    matches = [name for name in names if name and ref.startswith("refs/remotes/" + name + "/")]
    return matches[0] if len(matches) == 1 else None


def declared_sources(record: dict[str, Any]) -> AbstractContextManager[None]:
    """Resolve projects as the persisted inventory says: adopter-declared or suite layout."""
    from application_sources import adopter_sources

    inventory = record.get("project_inventory")
    if inventory not in (None, DECLARED_INVENTORY):
        raise ValueError("installation source names an unknown project inventory")
    return adopter_sources() if inventory == DECLARED_INVENTORY else nullcontext()


def declared_roster(source: Path, projects: tuple[str, ...] | None) -> dict[str, str]:
    """Version only the selected root-declared projects; never scan the rest of the tree."""
    from application_sources import adopter_sources, declared_projects

    if sys.version_info >= (3, 11):
        import tomllib
    else:  # pragma: no cover - Python 3.10 runtime
        import tomli as tomllib

    if not projects:
        raise ValueError("declared project inventory requires selected projects")
    with adopter_sources():
        locations = declared_projects(source)
    roster = {}
    for key in projects:
        directory = locations.get(key)
        if directory is None:
            raise ValueError("local source requires unique declared Python projects")
        manifest = directory / "pyproject.toml"
        try:
            version = tomllib.loads(manifest.read_text(encoding="utf-8"))["project"]["version"]
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, KeyError, TypeError) as exc:
            raise ValueError(f"{manifest}: invalid Python project") from exc
        if not isinstance(version, str):
            raise ValueError(f"{manifest}: invalid Python project")
        roster[key] = version
    return roster


def application_callbacks(
    record: dict[str, Any], component: str, primary: str, *,
    extras: tuple[str, ...], metadata: dict[str, Any], payload: Path,
) -> tuple[list[str] | None, list[str] | None, str | None]:
    """Setup/start callbacks and runtime scope for an emitted application declaration.

    Suite applications keep their name-keyed defaults. An adopter application owns only what
    its ``[tool.copilot-extensions.application]`` table declares: absent callbacks are empty,
    never a suite default chosen because its name happens to match a first-party one.
    """
    from runtime_application_project import install_callbacks, runtime_scope

    if record.get("project_inventory") != DECLARED_INVENTORY:
        setup, start = install_callbacks(primary, extras=extras, metadata=metadata)
        return setup, start, runtime_scope(component, metadata=metadata, payload=payload)
    tool = metadata.get("tool", {})
    settings = tool.get("copilot-extensions", {}) if isinstance(tool, dict) else {}
    if isinstance(settings, dict) and "application" in settings:
        setup, start = install_callbacks(primary, extras=extras, metadata=metadata)
    else:
        setup, start = [], []
    # Only the declaration supplies an adopter's scope: no plugin.json or suite name defaults.
    return setup, start, runtime_scope("", metadata=metadata)


def producer_procutil(record: dict[str, Any]) -> ModuleType | None:
    """Process ownership for acquiring an adopter application's registry dependencies.

    Suite applications keep their frozen agent-procutil package root. An adopter neither ships
    nor is trusted to supply that code, so the producer's own verified copy owns the processes.
    """
    if record.get("project_inventory") != DECLARED_INVENTORY:
        return None
    from installer_source_build import _load_procutil

    owned = preparation_process.procutil_module("owned_process").__file__
    if owned is None:
        raise ImportError("producer process ownership is unavailable")
    return _load_procutil(Path(owned).resolve().with_name("__init__.py"))
