"""The application producer's project requirements, checked while planning.

An adopting repository's project is admitted by the canonical producer only when it meets
rules that otherwise surface late, during installation, with producer-internal messages.
Planning mirrors them so a violating registration is ``malformed`` with a precise reason:

* ``tools/application_sources.project_locations``: the whole ``python-projects`` table must
  be ordinary names mapped to distinct contained directories outside any ``libs`` component;
* ``tools/local_install_source`` (adopter mode): a project key cannot name a suite component
  (``tools/standalone_python_artifacts.COMPONENTS``);
* ``libs/versioned-runtime/versioned_runtime_source.payload_package_version`` with
  ``tools/local_install_adopter.declared_roster``: with a ``plugin.json`` in the project
  directory its ``name`` must equal the key and its ``version`` string must equal the
  project's ``[project].version`` string; without one the project's normalized name must
  equal the key;
* ``tools/build_python_artifacts.build_wheel`` with ``tools/build_toolchain_lock``: wheels are
  built without build isolation by the locked setuptools toolchain, so only the setuptools
  backend is supported and every applicable ``[build-system].requires`` entry must name a
  locked toolchain package, without a direct URL or extras.

Every value is read from adopter-controlled TOML or JSON, so each check tolerates any parsed
type and reports a violation rather than raising.

Tests read the producer's constants to keep these mirrors from drifting.
"""
from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import PurePosixPath
import re

from packaging.markers import InvalidMarker, UndefinedComparison, UndefinedEnvironmentName
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

# tools/standalone_python_artifacts.COMPONENTS: suite components an adopter cannot select.
SUITE_COMPONENTS = frozenset({
    "fleet-manager", "pr-service", "chat-service", "dispatch-service", "ssh-service",
    "worktree-manager", "index-service", "index-engine",
})
# tools/build_toolchain_lock._LOCKED_TOOLCHAIN_PACKAGES: the only build requirements available.
LOCKED_TOOLCHAIN = ("setuptools", "wheel", "packaging")
# The locked toolchain's own backend; an absent backend is PEP 517's legacy setuptools default.
SUPPORTED_BACKENDS = frozenset({"setuptools.build_meta", "setuptools.build_meta:__legacy__"})
_SELECTOR = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def location_violation(locations: Mapping[object, object]) -> str | None:
    """Why the producer would reject the whole ``python-projects`` table, if it would."""
    seen: set[str] = set()
    for name, relative in locations.items():
        if not isinstance(name, str) or not _SELECTOR.fullmatch(name):
            return f"python-projects key {name!r} is not an ordinary project name"
        if (
            not isinstance(relative, str) or not relative or "\\" in relative or ":" in relative
            or "\0" in relative or PurePosixPath(relative).is_absolute()
            or any(part.lower() in {"", ".", "..", ".git"} for part in relative.split("/"))
        ):
            return f"python-projects {name} must be a contained relative directory"
        if "libs" in {part.lower() for part in relative.split("/")}:
            return f"python-projects {name} cannot be under a libs directory (vendored library)"
        if relative in seen:
            return f"python-projects {name} aliases another project's directory"
        seen.add(relative)
    return None


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key}")
        result[key] = value
    return result


def project_violation(key: str, metadata: Mapping[str, object], plugin_manifest: bytes | None) -> str | None:
    """Why the producer would refuse project ``key``, given its parsed ``pyproject.toml``.

    ``plugin_manifest`` is the committed ``plugin.json`` in the project directory, if any.
    """
    if key in SUITE_COMPONENTS:
        return f"project key {key} is reserved for a suite component"
    project = metadata.get("project")
    if not isinstance(project, dict):
        return f"project {key} has no [project] table"
    version = project.get("version")
    if not isinstance(version, str) or not version:
        return f"project {key} must declare a static [project].version string"
    if plugin_manifest is not None:
        try:
            manifest = json.loads(plugin_manifest.decode("utf-8"), object_pairs_hook=_unique)
        except (ValueError, UnicodeDecodeError, RecursionError):
            manifest = None
        if not isinstance(manifest, dict):
            return f"project {key}'s plugin.json is not a JSON object"
        if manifest.get("name") != key:
            return f"project {key}'s plugin.json name {manifest.get('name')!r} must equal its python-projects key"
        if manifest.get("version") != version:
            return (
                f"project {key}'s plugin.json version {manifest.get('version')!r} must equal its "
                f"pyproject [project].version {version!r} exactly"
            )
    else:
        name = project.get("name")
        if not isinstance(name, str) or canonicalize_name(name) != key:
            return (
                f"project {key}'s name {name!r} must equal its python-projects key "
                "(normalized) when its directory has no plugin.json"
            )
    return _build_violation(key, metadata.get("build-system"))


def _build_violation(key: str, build: object) -> str | None:
    if build is None:
        return None
    if not isinstance(build, dict):
        return f"project {key}'s [build-system] is not a table"
    backend = build.get("build-backend")
    if backend is not None and not isinstance(backend, str):
        return f"project {key}'s [build-system].build-backend is not a string"
    if backend is not None and backend not in SUPPORTED_BACKENDS:
        return (
            f"unsupported build backend {backend!r} for project {key}: the producer builds only "
            "setuptools.build_meta projects with its locked toolchain"
        )
    requires = build.get("requires", [])
    if not isinstance(requires, list) or not all(isinstance(value, str) for value in requires):
        return f"project {key}'s [build-system].requires is not a list of strings"
    for value in requires:
        try:
            requirement = Requirement(value)
            applicable = requirement.marker is None or requirement.marker.evaluate()
        except (InvalidRequirement, InvalidMarker, UndefinedComparison, UndefinedEnvironmentName, ValueError, TypeError):
            return f"project {key} has an invalid build requirement {value!r}"
        if not applicable:
            continue
        # tools/build_toolchain_lock: only bare locked packages from the governed index are installed.
        if requirement.url:
            return (
                f"project {key}'s build requirement {value!r} is a direct URL reference; the locked "
                "build toolchain installs only from the governed index"
            )
        if requirement.extras:
            return (
                f"project {key}'s build requirement {value!r} requests extra(s) "
                f"{', '.join(sorted(requirement.extras))}; the locked build toolchain installs only bare packages"
            )
        if canonicalize_name(requirement.name) not in LOCKED_TOOLCHAIN:
            return (
                f"project {key}'s build requirement {value!r} is not in the locked build toolchain "
                f"({', '.join(LOCKED_TOOLCHAIN)}); wheels are built without build isolation"
            )
    return None
