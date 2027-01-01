"""Canonical local-source freshness for the repository's cached test venvs."""
from __future__ import annotations

import hashlib
from collections.abc import Callable
import json
import os
import re
import shutil
import stat
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any
import uuid

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

from standalone_consumers import standalone_build_resources
# Static consumers use the declared tools root; runtime keeps both entry modes.
if TYPE_CHECKING or not __package__:
    from native_test_paths import native_test_path
else:
    from .native_test_paths import native_test_path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
if TYPE_CHECKING:
    from cache_directory_paths import ordinary_cache_root as ordinary_cache_root
else:
    from tools.cache_directory_paths import ordinary_cache_root as ordinary_cache_root  # noqa: E402

sys.path.insert(0, str(_ROOT / "libs" / "installer-engine"))
sys.path.insert(0, str(_ROOT / "libs" / "versioned-runtime"))
from installer_engine import _package_roots, _source_files  # noqa: E402
from versioned_runtime import fingerprint_source  # noqa: E402

FLEET_TEST_CONSUMERS = frozenset({
    "agent-bridge", "agent-index", "agent-pull-requests", "agent-dispatch", "agent-ssh",
    "agent-worktrees", "agent-vault", "gateway-entra",
})
PREPARATION_GENERATION = ".preparation-generation"


def interpreter_version() -> str:
    """Keep marker evaluation and cached installs on the exact runner binding."""
    return f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"


def preparation_generation(path: Path) -> str | None:
    """Read the bounded mutation generation while the environment lease is held."""
    marker = native_test_path(ordinary_cache_root(path) / PREPARATION_GENERATION)
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_reparse_tag", False) or info.st_size != 32:
        raise ValueError("Invalid test-environment preparation generation")
    with marker.open("rb") as stream:
        value = stream.read(33)
    if re.fullmatch(rb"[0-9a-f]{32}", value) is None:
        raise ValueError("Invalid test-environment preparation generation")
    return value.decode("ascii")


def advance_preparation_generation(path: Path) -> None:
    """Invalidate previews before an active, already-leased environment is mutated."""
    root = ordinary_cache_root(path)
    preparation_generation(root)
    temporary = native_test_path(root / (PREPARATION_GENERATION + ".new-" + uuid.uuid4().hex))
    try:
        with temporary.open("xb") as stream:
            stream.write(uuid.uuid4().hex.encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(native_test_path(root / PREPARATION_GENERATION))
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def has_dev_extra(project: Path) -> bool:
    """Read the development extra without executing package metadata."""
    try:
        data = tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return False
    return "dev" in data.get("project", {}).get("optional-dependencies", {})


def declared_test_requirements(plugin: Path, additional: tuple[str, ...]) -> tuple[str, ...]:
    """Select test-only declarations, never application runtime/core dependencies."""
    manifest = plugin / "pyproject.toml"
    declared: list[str] = []
    if manifest.is_file():
        data = tomllib.loads(manifest.read_text(encoding="utf-8"))
        project = data.get("project", {})
        if not isinstance(project, dict):
            raise ValueError("Test tooling requires a project table")
        extras = project.get("optional-dependencies", {})
        groups = data.get("dependency-groups", {})
        if not isinstance(extras, dict) or not isinstance(groups, dict):
            raise ValueError("Test tooling requires optional-dependencies and dependency-groups tables")
        selected = extras.get("dev", groups.get("dev", []))
        if not isinstance(selected, list) or any(not isinstance(value, str) for value in selected):
            raise ValueError("Test tooling requires a flat declared dev requirement list")
        declared = selected
    return tuple(dict.fromkeys(("pytest", *declared, *additional)))


def _dependency_entries(name: str, plugin: Path, repo: Path) -> list[tuple[Path, tuple[str, ...]]]:
    entries: list[tuple[Path, tuple[str, ...]]] = []
    manifest = plugin / "pyproject.toml"
    if manifest.is_file():
        extras = tomllib.loads(manifest.read_text(encoding="utf-8")).get(
            "project", {},
        ).get("optional-dependencies", {})
        entries.append((plugin, ("dev",) if "dev" in extras else ()))
    if name in FLEET_TEST_CONSUMERS:
        extra = {
            "agent-bridge": ("service-gateway",),
            "agent-index": ("auth",), "agent-pull-requests": ("service-gateway",),
            "agent-dispatch": ("service-gateway",), "agent-ssh": (), "agent-worktrees": ("auth",),
            "agent-vault": ("service-gateway",), "gateway-entra": ("runtime-authentication",),
        }[name]
        entries.append((repo / "fleet-manager", extra))
    if name == "agent-dispatch":
        entries.append((repo / "plugins" / "agent-pull-requests", ("fleet",)))
    if name == "worktree-manager":
        entries.append((repo / "plugins" / "agent-bridge", ()))
    if name == "payload-invocation":
        entries.append((repo / "libs" / "update-driver", ()))
    return entries


def retained_build_resources(name: str, repo: Path) -> tuple[Path, ...]:
    """Share standalone build inputs between preparation and cache freshness."""
    if name == "agent-remote-driver":
        return (repo / "libs/versioned-runtime",)
    if name == "worktree-manager":
        return standalone_build_resources(name, source_root=repo)
    return (
        standalone_build_resources("fleet-manager", source_root=repo)
        if name in FLEET_TEST_CONSUMERS else ()
    )


def _dependency_sources(name: str, plugin: Path, repo: Path) -> set[Path]:
    roots = set(retained_build_resources(name, repo))
    for entry, _ in _dependency_entries(name, plugin, repo):
        roots.update(_package_roots(entry))
    return roots


def _bind_extra(marker: str, extra: str) -> str | None:
    if not marker:
        return ""
    from packaging.markers import Marker

    def bind(node: Any) -> str | bool:
        if isinstance(node, tuple):
            left, operation, right = (part.serialize() for part in node)
            text = f"{left} {operation} {right}"
            if left == "extra" or right == "extra":
                other = right if left == "extra" else left
                if other[:1] not in {"'", '"'}:
                    raise ValueError("Extra markers require a named literal comparison")
                return Marker(text).evaluate({"extra": extra})
            return text
        groups: list[list[str | bool]] = [[]]
        for item in node:
            if item == "or":
                groups.append([])
            elif item != "and":
                groups[-1].append(bind(item))
        alternatives = []
        for group in groups:
            if any(value is False for value in group):
                continue
            terms = [value for value in group if isinstance(value, str)]
            if not terms:
                return True
            alternatives.append(" and ".join(f"({value})" for value in terms))
        return " or ".join(f"({value})" for value in alternatives) if alternatives else False

    # Fold only declaring-extra predicates; keep target predicates for UV.
    result = bind(Marker(marker)._markers)
    return None if result is False else "" if result is True else result


def _active_library_constraints(
    entries: list[tuple[Path, tuple[str, ...]]], packages: dict[str, Path],
    canonical: dict[str, Path],
) -> tuple[str, ...]:
    pending: list[tuple[Path, str, frozenset[str]]] = [
        (root, extra, frozenset()) for root, extras in entries for extra in ("", *extras)
    ]
    seen: set[tuple[Path, str, frozenset[str]]] = set()
    constraints: set[str] = set()
    metadata: dict[Path, dict[str, Any]] = {}
    while pending:
        root, extra, inherited = pending.pop()
        context = root, extra, inherited
        if context in seen:
            continue
        seen.add(context)
        if root not in metadata:
            metadata[root] = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
        data = metadata[root]
        uv = data.get("tool", {}).get("uv", {})
        if uv.get("dependency-metadata") or uv.get("extra-build-dependencies"):
            raise ValueError("Canonical test libraries cannot replace dependency metadata")
        project = data.get("project", {})
        optional = {
            re.sub(r"[-_.]+", "-", key).lower(): value
            for key, value in project.get("optional-dependencies", {}).items()
        }
        requirements = [
            *project.get("dependencies", []), *(optional.get(extra, []) if extra else []),
        ]
        for requirement in requirements:
            match = re.fullmatch(
                r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*"
                r"(?:\[([A-Za-z0-9._,\s-]+)\])?\s*([^;]*)(?:;(.*))?", requirement,
            )
            if match is None:
                raise ValueError("Test dependencies require named requirements")
            package = re.sub(r"[-_.]+", "-", match[1]).lower()
            specification = match[3].strip()
            # Bind the declaring extra, but let UV evaluate markers for its selected target.
            marker = _bind_extra((match[4] or "").strip(), extra)
            if marker is None:
                continue
            predicates = inherited | ({marker} if marker else set())
            if package in canonical:
                if "@" in specification:
                    raise ValueError("Canonical test libraries cannot replace direct source requirements")
                constraint = package + specification
                if predicates:
                    constraint += "; " + " and ".join(f"({value})" for value in sorted(predicates))
                constraints.add(constraint)
            if package in packages:
                extras = tuple(
                    re.sub(r"[-_.]+", "-", value.strip()).lower()
                    for value in (match[2] or "").split(",") if value.strip()
                )
                pending.extend(
                    (packages[package], selected, frozenset(predicates)) for selected in ("", *extras)
                )
    return tuple(sorted(constraints))


def _require_unconditional_sources(roots: set[Path]) -> None:
    for root in roots:
        manifest = root / "pyproject.toml"
        if not manifest.is_file():
            continue
        mappings = tomllib.loads(manifest.read_text(encoding="utf-8")).get(
            "tool", {},
        ).get("uv", {}).get("sources", {})
        for entries in mappings.values():
            for entry in entries if isinstance(entries, list) else [entries]:
                if isinstance(entry, dict) and {"marker", "extra", "group"} & entry.keys():
                    raise ValueError("Canonical test composition requires unconditional source mappings")


def canonical_test_sources(
    name: str, plugin: Path, repo: Path, *, include_unique: bool = False,
) -> tuple[dict[str, Path], tuple[str, ...]]:
    roots = _dependency_sources(name, plugin, repo)
    sources: dict[str, set[Path]] = {}
    for root in roots:
        manifest = root / "pyproject.toml"
        if manifest.is_file():
            package = tomllib.loads(manifest.read_text(encoding="utf-8")).get("project", {}).get("name")
            if not isinstance(package, str):
                continue
            key = re.sub(r"[-_.]+", "-", package).lower()
            sources.setdefault(key, set()).add(root)
    duplicates = {key for key, paths in sources.items() if len(paths) > 1}
    if not duplicates and not include_unique:
        return {}, ()
    canonical: dict[str, Path] = {}
    for manifest in sorted((repo / "libs").glob("*/pyproject.toml")):
        package = tomllib.loads(manifest.read_text(encoding="utf-8")).get("project", {}).get("name")
        if not isinstance(package, str):
            continue
        key = re.sub(r"[-_.]+", "-", package).lower()
        if key in duplicates or (include_unique and key in sources):
            if key in canonical:
                raise ValueError(f"Test library has multiple canonical sources: {key}")
            _package_roots(manifest.parent)
            canonical[key] = manifest.parent.resolve(strict=True)
    if missing := duplicates - canonical.keys():
        raise ValueError(f"Test dependencies have conflicting non-library sources: {sorted(missing)}")
    packages = {key: canonical.get(key, next(iter(paths))) for key, paths in sources.items()}
    for source in canonical.values():
        for root in _package_roots(source):
            roots.add(root)
            manifest = root / "pyproject.toml"
            package = tomllib.loads(manifest.read_text(encoding="utf-8"))["project"]["name"]
            packages.setdefault(re.sub(r"[-_.]+", "-", package).lower(), root)
    _require_unconditional_sources(roots)
    return canonical, _active_library_constraints(
        _dependency_entries(name, plugin, repo), packages, canonical,
    )


def source_resolution_arguments(name: str, plugin: Path, repo: Path, venv: Path) -> list[str]:
    overrides, _ = canonical_test_sources(name, plugin, repo)
    _, constraints = canonical_test_sources(name, plugin, repo, include_unique=True)
    if not overrides and not constraints:
        return []
    arguments = []
    if overrides:
        override_file = venv / ".source-overrides.txt"
        override_file.write_text("".join(
            f"{package} @ {source.as_uri()}\n" for package, source in sorted(overrides.items())
        ), encoding="utf-8")
        arguments.extend(["--override", str(override_file)])
    # UV overrides also replace version requirements; retain those bounds separately.
    constraint_file = venv / ".source-constraints.txt"
    constraint_file.write_text("".join(
        requirement + "\n" for requirement in constraints
    ), encoding="utf-8")
    return [*arguments, "--constraint", str(constraint_file)]


def dependency_fingerprint(
    name: str, plugin: Path, repo: Path, runner_dependencies: tuple[str, ...],
) -> str:
    roots = _dependency_sources(name, plugin, repo)
    overrides, _ = canonical_test_sources(name, plugin, repo)
    for source in overrides.values():
        roots.update(_package_roots(source))
    for root in roots:
        root.resolve(strict=True)
    files = _source_files(tuple(sorted(roots)))
    source_hash = fingerprint_source(files) if files else ""
    digest = hashlib.sha256(b"plugin-test-cache-source-v1\n")
    digest.update(source_hash.encode("ascii"))
    for package, source in sorted(overrides.items()):
        digest.update(f"canonical-test-source:{package}:{source}\n".encode("utf-8"))
    if name == "agent-worktrees":
        digest.update(b"native-bootstrap-uv-cache-v1\n")
    for dependency in runner_dependencies:
        digest.update(f"runner:{dependency}\n".encode("utf-8"))
    inputs = source_version_inputs(name, plugin, repo)
    if inputs is not None:
        import json
        digest.update(json.dumps(inputs, sort_keys=True).encode("utf-8"))
    return digest.hexdigest()


def source_version_inputs(name: str, plugin: Path, repo: Path) -> dict[str, Any] | None:
    overrides, constraints = canonical_test_sources(name, plugin, repo, include_unique=True)
    if not overrides or not any(re.search(r"[<>=!~]", value.split(";")[0]) for value in constraints):
        return None
    from plugin_test_source_versions import version_inputs
    roots = _dependency_sources(name, plugin, repo)
    selected, _ = canonical_test_sources(name, plugin, repo)
    for path in roots:
        manifest = path / "pyproject.toml"
        if manifest.is_file():
            package = tomllib.loads(manifest.read_text(encoding="utf-8"))["project"]["name"]
            key = re.sub(r"[-_.]+", "-", package).lower()
            if key in overrides:
                selected.setdefault(key, path)
    for package, path in overrides.items():
        selected.setdefault(package, path)
        roots.update(_package_roots(path))
    return version_inputs(
        repo, overrides, constraints, _source_files(tuple(sorted(roots))), selected=selected,
    )


def prepare_version_sources(
    name: str, plugin: Path, repo: Path, venv: Path, *, deadline: float | None,
) -> tuple[Path, Path, dict[str, Any] | None]:
    from plugin_test_source_versions import prepare_sources
    from promotion_source_archive import composition_budget
    with composition_budget(deadline):
        inputs = source_version_inputs(name, plugin, repo)
        if inputs is None:
            return repo, plugin, None
        if deadline is None:
            raise ValueError("source version preparation requires the caller's aggregate deadline")
        roots = _dependency_sources(name, plugin, repo)
        overrides, _ = canonical_test_sources(name, plugin, repo, include_unique=True)
        for path in overrides.values():
            roots.update(_package_roots(path))
        return prepare_sources(
            repo, plugin, venv, inputs, _source_files(tuple(sorted(roots))), deadline=deadline,
        )


def read_preparation_stamp(
    name: str, plugin: Path, repo: Path, venv: Path, *, deadline: float | None,
) -> str:
    previous = (venv / ".dep-fingerprint").read_text(encoding="utf-8").strip()
    if not previous.startswith("{"):
        return previous
    record = json.loads(previous)
    if deadline is None:
        raise ValueError("prepared source reuse requires the caller's deadline")
    if record["source_versions"]["inputs"] != source_version_inputs(name, plugin, repo):
        raise ValueError("prepared source provenance differs from current inputs")
    from plugin_test_source_versions import validate_prepared
    validate_prepared(venv, record["source_versions"], deadline=deadline)
    fingerprint = record["fingerprint"]
    if not isinstance(fingerprint, str):
        raise ValueError("prepared source fingerprint is not a string")
    return fingerprint


def write_preparation_stamp(
    venv: Path, fingerprint: str, record: dict[str, Any] | None, *, private_state: str | None,
    deadline: float | None = None, current_fingerprint: str | None = None,
) -> None:
    if record is None:
        if (venv / ".dep-fingerprint.pending").exists():
            from plugin_test_source_versions import stage_ready
            stage_ready(venv, fingerprint)
        else:
            (venv / ".dep-fingerprint").write_text(fingerprint, encoding="utf-8")
        return
    from plugin_test_source_versions import stage_ready, validate_prepared
    if deadline is None:
        raise ValueError("prepared source completion requires the caller's deadline")
    validate_prepared(venv, record, deadline=deadline)
    if current_fingerprint != fingerprint:
        raise ValueError("test source inputs changed during preparation")
    record["preparation_owner"] = {
        "private_state": private_state, "leased_environment": str(venv),
    }
    stage_ready(venv, json.dumps({
        "fingerprint": fingerprint, "source_versions": record,
    }, sort_keys=True))


def stage_cached_preparation(venv: Path) -> None:
    if (venv / ".dep-fingerprint.pending").exists():
        from plugin_test_source_versions import stage_ready
        stage_ready(venv, (venv / ".dep-fingerprint").read_text(encoding="utf-8"))


def run_with_test_tooling(entry: Callable[[], int]) -> int:
    if {"-h", "--help"} & set(sys.argv[1:]):
        return entry()
    try:
        from importlib.metadata import version
        from packaging.version import Version
        ready = Version(version("packaging")) >= Version("23")
    except ImportError:
        ready = False
    if ready:
        return entry()
    from run_python_with import main
    return main([
        "--with", "packaging>=23", "--",
        str(Path(__file__).with_name("run-plugin-tests.py")), *sys.argv[1:],
    ])


_EXTRA_EDITABLE_SOURCES: dict[str, tuple[tuple[str, str], ...]] = {
    "agent-bridge": (("fleet-manager", "[service-gateway]"),),
    "agent-index": (("fleet-manager", "[auth]"),),
    "agent-worktrees": (("fleet-manager", "[auth]"),),
    "agent-dispatch": (
        ("plugins/agent-pull-requests", "[fleet]"),
        ("fleet-manager", "[service-gateway]"),
    ),
    "agent-pull-requests": (("fleet-manager", "[service-gateway]"),),
    "agent-vault": (("fleet-manager", "[service-gateway]"),),
    "agent-ssh": (("fleet-manager", ""),),
    "gateway-entra": (("fleet-manager", "[runtime-authentication]"),),
}


def extra_editable_arguments(name: str, source_repo: Path) -> list[str]:
    arguments: list[str] = []
    for relative, extra in _EXTRA_EDITABLE_SOURCES.get(name, ()):
        arguments.extend(["-e", f"{source_repo.joinpath(*relative.split('/'))}{extra}"])
    return arguments


def clear_cache_contents(
    path: Path, *, preserve: frozenset[str] = frozenset({
        PREPARATION_GENERATION, ".dep-fingerprint.pending",
    }),
) -> None:
    """Clear a leased environment, preserving its mutation generation by default."""
    root = native_test_path(ordinary_cache_root(path))
    for child in root.iterdir():
        if child.name in preserve:
            continue
        if child.is_symlink():
            child.unlink()
        elif (
            callable(is_junction := getattr(child, "is_junction", None)) and is_junction()
        ) or (
            os.name == "nt"
            and getattr(child.lstat(), "st_reparse_tag", 0) == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT")
        ):
            child.rmdir()
        elif child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()
