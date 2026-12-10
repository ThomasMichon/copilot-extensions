"""Discover this machine's requirement-package set.

``~/.copilot/`` is machine-global, but a machine can host several harness
*projects*. So restore is **machine-scoped**: the union of every discovered
package, not the current anchor.

Discovery is scoped to **adopted projects** -- the ``projects`` in
``~/.agent-worktrees/projects.yaml`` (the adoption/launch registry) -- not every
cloned repo. That registry is name-keyed to ``repos.yaml``, which remains the
single owning store of each project's path; discovery reads projects.yaml for the
*candidate set* and repos.yaml only to *resolve paths*. Both are upstream-owned
facts, so the discovery set is never state ``agent-machines`` itself manages (no
recursion).

À la carte independence: if the registry is absent (agent-worktrees not
installed), the adopted-project source degrades to an empty set. Discovery
never *requires* a sibling plugin -- see ``user_scoped_packages()``/
``user_package_root()`` below for the repo-free, registry-free source
``discover()`` always additionally scans, so a machine with no bound
knowledge/control repo (or agent-worktrees entirely absent) can still declare
desired state, most commonly opting into the ``self-update`` schedule.
"""

from __future__ import annotations

import json
import os
import platform  # noqa: F401 - preserve the public platform monkeypatch seam
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from . import identity as _identity
from .manifest import ManifestError, RequirementPackage, load_package

CANONICAL_MACHINE_STATE_ROOT = Path(".copilot-extensions") / "agent-machines"
LEGACY_MACHINE_STATE_ROOT = ".agent-machines"  # marketplace-isolation: allow legacy-compatibility
MACHINE_STATE_ROOT = str(CANONICAL_MACHINE_STATE_ROOT)
ALL_PACKAGES_DIR = "all"
MACHINES_PACKAGES_DIR = "machines"
#: Retired flat package directory. Discovery never reads it; ``doctor``
#: reports it and ``migrate`` moves its packages to the canonical root.
RETIRED_MACHINE_STATE_DIR = ".github/machine-state"
MARKETPLACE_OVERLAYS_DIR = CANONICAL_MACHINE_STATE_ROOT / "marketplaces"
PROJECT_CONFIG_FILE = "config.yaml"
_AWT = ".agent-worktrees"  # marketplace-isolation: allow registry
REPO_CONFIG_FILE = Path(_AWT) / "config.yaml"


def home() -> Path:
    return Path(os.path.expanduser("~"))


def current_machine() -> str:
    """Current execution identity used for package gates, not hardware inventory."""
    return _current_identity().canonical


def _current_identity(candidates: list[RepoCandidate] | None = None) -> _identity.MachineIdentity:
    roots = candidate_repos() if candidates is None else candidates
    identity = _identity.resolve_machine(topology_repos=(candidate.path for candidate in roots))
    for warning in identity.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    return identity


def current_platform() -> str:
    """Return the registry path-key for this platform: windows | wsl | linux."""
    return _identity.detect_platform()


def _registry_dir(home_dir: Path | None) -> Path:
    """The Worktrees registry: the suite registry from an application slot."""
    if home_dir is None:
        from configuration_context.footprint import application_root, registry_root

        application = application_root("agent-machines", origin=__file__)
        if application is not None:
            return registry_root(application)
    return (home_dir or home()) / _AWT


def registry_path(home_dir: Path | None = None) -> Path:
    return _registry_dir(home_dir) / "repos.yaml"


def projects_path(home_dir: Path | None = None) -> Path:
    return _registry_dir(home_dir) / "projects.yaml"


def global_config_path(home_dir: Path | None = None) -> Path:
    return _registry_dir(home_dir) / PROJECT_CONFIG_FILE


@dataclass
class DiscoveredRepo:
    """A registered repo that carries applicable requirement packages."""

    name: str
    path: Path
    enabled: bool
    packages: list[RequirementPackage] = field(default_factory=list)


@dataclass(frozen=True)
class RepoCandidate:
    """One adopted or relationship-required repository considered for discovery."""

    name: str
    path: Path
    required_by: tuple[str, ...] = ()

    @property
    def required(self) -> bool:
        return bool(self.required_by)


def resolve_repo_path(
    name: str, entry: dict[str, Any], srcroot: dict[str, Any], plat: str,
) -> Path | None:
    """Resolve a repo's checkout path on ``plat`` from its registry entry.

    Paths in ``repos.yaml`` may be written with a ``~`` home shorthand (e.g. a
    WSL entry ``wsl: ~/src/private-downstream-repo``), so every resolved path is
    ``expanduser()``-ed. Without this, ``Path('~/src/...').is_dir()`` is False in
    :func:`discover`, the repo is silently skipped, and none of its machine-state
    packages are discovered.
    """
    if isinstance(entry, dict) and entry.get(plat):
        return Path(str(entry[plat])).expanduser()
    root = srcroot.get(plat)
    if root:
        return (Path(str(root)) / name).expanduser()
    return None


def read_registry(path: Path | None = None) -> dict[str, Any]:
    """Read ``repos.yaml`` (graceful): return ``{}`` when it is missing/unreadable."""
    path = path or registry_path()
    if not path.exists():
        return {}
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return {}


def read_projects(path: Path | None = None) -> dict[str, Any]:
    """Read ``projects.yaml`` (graceful): return ``{}`` when missing/unreadable."""
    path = path or projects_path()
    if not path.exists():
        return {}
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return {}


def read_global_config(path: Path | None = None) -> dict[str, Any]:
    """Read the machine-wide agent-worktrees config, gracefully when absent."""
    path = path or global_config_path()
    if not path.is_file():
        return {}
    try:
        config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return {}
    return config if isinstance(config, dict) else {}


def _project_config(project: Any) -> dict[str, Any]:
    """Read one adopted project's machine-local config without requiring agent-worktrees."""
    if not isinstance(project, dict) or not project.get("config_dir"):
        return {}
    path = Path(str(project["config_dir"])).expanduser() / PROJECT_CONFIG_FILE
    if not path.is_file():
        return {}
    try:
        config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return {}
    return config if isinstance(config, dict) else {}


def _registered_repo_entry(
    repos: dict[str, Any], name: str,
) -> tuple[str, dict[str, Any]] | None:
    """Return a canonical registry entry, matching repository names case-insensitively."""
    folded = name.casefold()
    for registered_name, entry in repos.items():
        if str(registered_name).casefold() == folded and isinstance(entry, dict):
            return str(registered_name), entry
    return None


def _repo_requires_external_state(repo_path: Path) -> bool:
    """Return whether committed repo config activates the knowledge relationship."""
    candidates = (
        repo_path / ".copilot-extensions" / "agent-worktrees" / PROJECT_CONFIG_FILE,
        repo_path / REPO_CONFIG_FILE,
    )
    for path in candidates:
        if not path.is_file():
            continue
        try:
            config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            return False
        if not isinstance(config, dict):
            return False
        return bool(config.get("stateless") or config.get("requires_external_state_root"))
    return False


def adopted_project_repos(
    registry: dict[str, Any] | None = None,
    projects: dict[str, Any] | None = None,
) -> list[RepoCandidate]:
    """Resolve adopted project roots without evaluating supplemental bindings."""
    proj = projects if projects is not None else read_projects()
    reg = registry if registry is not None else read_registry()
    if not isinstance(proj, dict) or not isinstance(reg, dict):
        return []
    project_entries = proj.get("projects") or {}
    if not isinstance(project_entries, dict):
        return []
    repos = reg.get("repos") or {}
    srcroot = reg.get("srcroot") or {}
    if not isinstance(repos, dict):
        repos = {}
    if not isinstance(srcroot, dict):
        srcroot = {}
    plat = current_platform()
    candidates: dict[str, RepoCandidate] = {}
    for raw_name in project_entries:
        name = str(raw_name)
        registered = _registered_repo_entry(repos, name)
        canonical_name = registered[0] if registered else name
        entry = registered[1] if registered else {}
        path = resolve_repo_path(canonical_name, entry, srcroot, plat)
        if path is not None:
            candidates.setdefault(
                canonical_name.casefold(),
                RepoCandidate(name=canonical_name, path=path),
            )
    return list(candidates.values())


def _bound_supplement(
    project_name: str,
    project: Any,
    project_path: Path,
    *,
    repos: dict[str, Any],
    srcroot: dict[str, Any],
    global_config: dict[str, Any],
    platform_name: str,
) -> RepoCandidate | None:
    """Resolve one project's active direct supplemental repository."""
    if not project_path.is_dir() or not _repo_requires_external_state(project_path):
        return None
    project_config = _project_config(project)
    knowledge_repo = (
        project_config.get("knowledge_repo")
        or global_config.get("knowledge_repo")
    )
    if not knowledge_repo:
        return None
    if not isinstance(knowledge_repo, str):
        raise ManifestError(
            f"project {project_name!r} config: knowledge_repo must be a repository name"
        )
    required_name = knowledge_repo.strip()
    if not required_name or required_name.casefold() == project_name.casefold():
        return None
    registered = _registered_repo_entry(repos, required_name)
    if registered is None:
        raise ManifestError(
            f"project {project_name!r} binds supplemental repo {required_name!r}, "
            "but it has no canonical repos.yaml entry"
        )
    supplemental_name, entry = registered
    supplemental_path = resolve_repo_path(
        supplemental_name,
        entry,
        srcroot,
        platform_name,
    )
    if supplemental_path is None:
        raise ManifestError(
            f"project {project_name!r} binds supplemental repo "
            f"{supplemental_name!r}, but its repos.yaml entry has no path for "
            f"platform {platform_name!r}"
        )
    return RepoCandidate(
        name=supplemental_name,
        path=supplemental_path,
        required_by=(project_name,),
    )


def resolve_registered_repo(
    name: str,
    registry: dict[str, Any] | None = None,
) -> tuple[str, Path] | None:
    """Resolve one canonical repos.yaml entry without requiring project adoption."""
    reg = registry if registry is not None else read_registry()
    if not isinstance(reg, dict):
        return None
    repos = reg.get("repos") or {}
    srcroot = reg.get("srcroot") or {}
    if not isinstance(repos, dict):
        return None
    if not isinstance(srcroot, dict):
        srcroot = {}
    registered = _registered_repo_entry(repos, name)
    if registered is None:
        return None
    canonical_name, entry = registered
    path = resolve_repo_path(canonical_name, entry, srcroot, current_platform())
    return (canonical_name, path) if path is not None else None


def registered_repos(registry: dict[str, Any] | None = None) -> list[RepoCandidate]:
    """Resolve every canonical repos.yaml entry without relationship evaluation."""
    reg = registry if registry is not None else read_registry()
    if not isinstance(reg, dict):
        return []
    repos = reg.get("repos") or {}
    srcroot = reg.get("srcroot") or {}
    if not isinstance(repos, dict):
        return []
    if not isinstance(srcroot, dict):
        srcroot = {}
    plat = current_platform()
    candidates: list[RepoCandidate] = []
    for raw_name, raw_entry in repos.items():
        name = str(raw_name)
        entry = raw_entry if isinstance(raw_entry, dict) else {}
        path = resolve_repo_path(name, entry, srcroot, plat)
        if path is not None:
            candidates.append(RepoCandidate(name=name, path=path))
    return candidates


def candidate_repos(
    registry: dict[str, Any] | None = None,
    projects: dict[str, Any] | None = None,
) -> list[RepoCandidate]:
    """Resolve adopted projects plus their declared supplemental package repositories.

    Adopted projects remain the discovery roots. A project's machine-local
    ``knowledge_repo`` binding contributes one required supplemental repository.
    Supplemental repositories must have a canonical ``repos.yaml`` entry. Once
    registered, normal registry resolution applies: an explicit platform path or
    the registry's declared ``srcroot``. An unregistered checkout at a conventional
    source-root path is never accepted.
    """
    proj = projects if projects is not None else read_projects()
    reg = registry if registry is not None else read_registry()
    if not isinstance(proj, dict) or not isinstance(reg, dict):
        return []
    project_entries = proj.get("projects") or {}
    if not isinstance(project_entries, dict):
        return []
    repos = reg.get("repos") or {}
    srcroot = reg.get("srcroot") or {}
    if not isinstance(repos, dict):
        repos = {}
    if not isinstance(srcroot, dict):
        srcroot = {}
    plat = current_platform()
    global_config = read_global_config()

    candidates = {
        candidate.name.casefold(): candidate
        for candidate in adopted_project_repos(reg, proj)
    }

    for raw_project_name, project in project_entries.items():
        project_name = str(raw_project_name)
        project_candidate = candidates.get(project_name.casefold())
        if project_candidate is None:
            continue
        supplemental = _bound_supplement(
            project_name,
            project,
            project_candidate.path,
            repos=repos,
            srcroot=srcroot,
            global_config=global_config,
            platform_name=plat,
        )
        if supplemental is None:
            continue
        folded = supplemental.name.casefold()
        existing = candidates.get(folded)
        prior_owners = existing.required_by if existing else ()
        required_by = tuple(sorted(set((*prior_owners, project_name))))
        candidates[folded] = RepoCandidate(
            name=supplemental.name,
            path=supplemental.path,
            required_by=required_by,
        )
    return list(candidates.values())


def project_scope_repos(
    project_name: str,
    project_path: Path,
    project_anchor: Path | None = None,
    registry: dict[str, Any] | None = None,
    projects: dict[str, Any] | None = None,
    global_config: dict[str, Any] | None = None,
) -> list[RepoCandidate] | None:
    """Resolve one adopted project plus its direct required supplement.

    ``None`` means ``project_name`` is not an adopted project, so callers should
    preserve standalone repository-local behavior. An adopted project always
    returns itself first. Its active ``knowledge_repo`` relationship contributes
    one canonically registered supplemental repository; relationships are not
    traversed transitively.
    """
    proj = projects if projects is not None else read_projects()
    reg = registry if registry is not None else read_registry()
    if not isinstance(proj, dict) or not isinstance(reg, dict):
        return None
    project_entries = proj.get("projects") or {}
    if not isinstance(project_entries, dict):
        return None
    anchor = (project_anchor or project_path).resolve()
    adopted = next(
        (
            candidate
            for candidate in adopted_project_repos(reg, proj)
            if candidate.name.casefold() == project_name.casefold()
            and candidate.path.resolve() == anchor
        ),
        None,
    )
    if adopted is None:
        return None
    matched_project = next(
        (
            (str(raw_name), entry)
            for raw_name, entry in project_entries.items()
            if str(raw_name).casefold() == adopted.name.casefold()
        ),
        None,
    )
    if matched_project is None:
        return None

    canonical_project, project = matched_project
    selected = [RepoCandidate(name=project_name, path=project_path)]
    repos = reg.get("repos") or {}
    srcroot = reg.get("srcroot") or {}
    if not isinstance(repos, dict):
        repos = {}
    if not isinstance(srcroot, dict):
        srcroot = {}
    supplemental = _bound_supplement(
        canonical_project,
        project,
        project_path,
        repos=repos,
        srcroot=srcroot,
        global_config=global_config if global_config is not None else read_global_config(),
        platform_name=current_platform(),
    )
    if supplemental is None:
        return selected
    selected.append(supplemental)
    return selected


def repo_enables_agent_machines(repo_path: Path) -> bool:
    """True when the repo's copilot settings enable an ``agent-machines`` plugin.

    Reads the repo's plugin settings across both the Copilot-native and Claude
    conventions (native preferred, Claude fallback) via ``plugin_resolve`` so a
    repo that declares its config in ``.claude/settings.json`` is honored too.
    """
    from plugin_resolve import read_repo_settings

    enabled = read_repo_settings(repo_path).enabled
    return any(str(k).startswith("agent-machines") and v for k, v in enabled.items())


def _yaml_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    direct = sorted(directory.glob("*.yaml")) + sorted(directory.glob("*.yml"))
    nested = sorted(
        path for path in directory.rglob("*")
        if path.is_file()
        and path.suffix.casefold() in {".yaml", ".yml"}
        and path.parent != directory
    )
    if nested:
        paths = ", ".join(str(path) for path in nested)
        raise ManifestError(
            f"{directory}: requirement packages must be direct children; "
            f"nested YAML files found: {paths}"
        )
    return direct


def _load_installation_context() -> dict[str, Any] | None:
    raw = os.environ.get("COPILOT_EXTENSIONS_CONTEXT", "").strip()
    if not raw:
        return None
    try:
        if raw.startswith("{"):
            value = json.loads(raw)
        else:
            value = json.loads(Path(raw).expanduser().read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _installation_marketplace_id() -> str | None:
    context = _load_installation_context()
    if context is None:
        return None
    marketplace_id = context.get("marketplaceId")
    if not isinstance(marketplace_id, str) or not marketplace_id.strip():
        return None
    return marketplace_id.strip()


def _validate_canonical_root(root: Path) -> None:
    allowed_dirs = {ALL_PACKAGES_DIR, MACHINES_PACKAGES_DIR}
    for child in sorted(root.iterdir()):
        if child.is_dir() and child.name in allowed_dirs:
            continue
        if (
            child.is_dir()
            and child.name == "marketplaces"
            and root.name == "agent-machines"
            and root.parent.name == ".copilot-extensions"
        ):
            continue
        if child.is_file() and child.name.casefold() == "readme.md":
            continue
        raise ManifestError(
            f"{child}: unsupported entry under {MACHINE_STATE_ROOT}; "
            f"packages belong directly under {ALL_PACKAGES_DIR}/ or "
            f"{MACHINES_PACKAGES_DIR}/<machine>/"
        )


def _selected_repo_package_root(repo_path: Path) -> Path | None:
    canonical = repo_path / MACHINE_STATE_ROOT
    if canonical.exists():
        return canonical
    legacy = repo_path / LEGACY_MACHINE_STATE_ROOT
    return legacy if legacy.exists() else None


def _marketplace_overlay_root(repo_path: Path) -> Path | None:
    marketplace_id = _installation_marketplace_id()
    if not marketplace_id:
        return None
    candidate = repo_path / MARKETPLACE_OVERLAYS_DIR / marketplace_id
    return candidate if candidate.exists() else None


def _structured_package_files(
    root: Path,
    machine: str,
    accepted_machines: tuple[str, ...] | None = None,
) -> list[Path]:
    _validate_canonical_root(root)
    files = _yaml_files(root / ALL_PACKAGES_DIR)
    machine_dir = _machine_package_dir(root, machine, accepted_machines)
    if machine_dir is not None:
        files.extend(_yaml_files(machine_dir))
    return files


def _package_file_layers_in_repo(
    repo_path: Path,
    machine: str,
    accepted_machines: tuple[str, ...] | None = None,
) -> list[tuple[str, list[Path]]]:
    layers: list[tuple[str, list[Path]]] = []
    root = _selected_repo_package_root(repo_path)
    if root is not None:
        layers.append(
            ("structured", _structured_package_files(root, machine, accepted_machines))
        )
    overlay = _marketplace_overlay_root(repo_path)
    if overlay is not None:
        layers.append(("structured", _structured_package_files(overlay, machine, accepted_machines)))
    return layers


def _machine_package_dir(
    root: Path,
    machine: str,
    accepted_machines: tuple[str, ...] | None = None,
) -> Path | None:
    machines_dir = root / MACHINES_PACKAGES_DIR
    if not machines_dir.is_dir():
        return None
    accepted = {
        name.casefold() for name in (accepted_machines or (machine,))
    }
    matches = sorted(
        child for child in machines_dir.iterdir()
        if child.is_dir() and child.name.casefold() in accepted
    )
    if len(matches) > 1:
        names = ", ".join(str(path) for path in matches)
        raise ManifestError(
            f"{machines_dir}: multiple machine directories match {machine!r}: {names}"
        )
    return matches[0] if matches else None


def package_files_in_repo(
    repo_path: Path,
    machine: str,
    accepted_machines: tuple[str, ...] | None = None,
) -> list[Path]:
    """Resolve effective package files with bounded legacy fallback.

    ``.copilot-extensions/agent-machines/`` is authoritative whenever it
    exists. Legacy ``.agent-machines/`` remains readable only when the
    canonical root is absent. The retired ``.github/machine-state/``
    directory is never read. An explicit marketplace overlay under
    ``.copilot-extensions/agent-machines/marketplaces/<marketplace-id>/`` may
    add or replace packages on top of the selected base layer.
    """
    files: list[Path] = []
    for _kind, layer_files in _package_file_layers_in_repo(
        repo_path, machine, accepted_machines
    ):
        files.extend(layer_files)
    return files


def packages_in_repo(
    repo_path: Path,
    repo_name: str,
    machine: str,
    source_anchor: Path | None = None,
    accepted_machines: tuple[str, ...] | None = None,
) -> list[RequirementPackage]:
    """Load and gate-filter the requirement packages carried by ``repo_path``."""
    return _load_packages_from_layers(
        _package_file_layers_in_repo(repo_path, machine, accepted_machines),
        repo_name,
        machine,
        source_anchor or repo_path,
        accepted_machines,
    )


def _load_packages_from_layers(
    layers: list[tuple[str, list[Path]]],
    repo_name: str,
    machine: str,
    source_anchor: Path,
    accepted_machines: tuple[str, ...] | None = None,
) -> list[RequirementPackage]:
    out: list[RequirementPackage] = []
    selected: dict[str, int] = {}
    for layout_kind, layer_files in layers:
        layer_names: dict[str, Path] = {}
        for pkg_file in layer_files:
            pkg = load_package(
                pkg_file,
                source_repo=repo_name,
                source_anchor=source_anchor,
            )
            machine_scoped = (
                layout_kind == "structured"
                and pkg_file.parent.parent.name == MACHINES_PACKAGES_DIR
            )
            applies = pkg.applies_to(machine, accepted_machines)
            if machine_scoped and not applies:
                raise ManifestError(
                    f"{pkg_file}: package gate excludes its containing machine "
                    f"directory {pkg_file.parent.name!r}; machine-scoped packages "
                    "must omit gate, use '*', or include that machine"
                )
            if not applies:
                continue
            if layout_kind == "structured" and pkg.name in layer_names:
                raise ManifestError(
                    f"{pkg_file}: package {pkg.name!r} duplicates {layer_names[pkg.name]}; "
                    "files under all/ and machines/<machine>/ are independent complete "
                    "packages and must have unique package names"
                )
            layer_names[pkg.name] = pkg_file
            if layout_kind == "structured":
                if pkg.name in selected:
                    out[selected[pkg.name]] = pkg
                else:
                    selected[pkg.name] = len(out)
                    out.append(pkg)
            else:
                out.append(pkg)
    return out


#: Name reported for the synthetic, non-repo package source below (never a
#: real adopted project, so it can't collide with one).
USER_SCOPE_NAME = "user"


def user_package_root(home_dir: Path | None = None) -> Path:
    """Home-relative requirement-package root usable with **no adopted repo**.

    A machine with no bound knowledge/control repo (or none reachable) still
    needs somewhere to declare desired state -- most commonly, opting itself
    into the ``self-update`` watchdog/sweep schedule. This root is structured
    exactly like a repo's canonical ``.copilot-extensions/agent-machines/``
    (``all/`` + ``machines/<machine>/``), but requires no adoption, registry,
    or repository at all. Always scanned by :func:`discover`, alongside every
    adopted repo's own packages -- not only as a no-repo fallback -- so it also
    works standalone (agent-worktrees entirely absent).
    """
    return (home_dir or home()) / ".agent-machines" / "config"


def user_scoped_packages(
    machine: str,
    accepted_machines: tuple[str, ...] | None = None,
    home_dir: Path | None = None,
) -> list[RequirementPackage]:
    """Load and gate-filter requirement packages from :func:`user_package_root`.

    Returns ``[]`` when the root does not exist -- this source is always
    optional, never required.
    """
    root = user_package_root(home_dir)
    if not root.is_dir():
        return []
    files = _structured_package_files(root, machine, accepted_machines)
    return _load_packages_from_layers(
        [("structured", files)], USER_SCOPE_NAME, machine, root, accepted_machines
    )


def discover(
    machine: str | None = None,
    registry: dict[str, Any] | None = None,
    projects: dict[str, Any] | None = None,
    require_enable: bool = False,
    accepted_machines: tuple[str, ...] | None = None,
) -> list[DiscoveredRepo]:
    """Return the adopted projects on this machine that contribute packages.

    The candidate set is ``projects.yaml`` (adopted harness projects); each path
    is resolved from ``repos.yaml`` (which owns paths). A project is included when
    it (a) carries canonical
    ``.copilot-extensions/agent-machines/all/`` or
    ``.copilot-extensions/agent-machines/machines/<machine>/`` packages that
    (b) gate to ``machine``. Plugin-enable status is annotated; set
    ``require_enable`` to also require the project to enable
    ``agent-machines``. The legacy ``.agent-machines/`` location is used only
    when the canonical root is absent. A home-relative
    :func:`user_package_root` (no adopted repo required) is always
    additionally scanned -- see its docstring.
    """
    candidates = candidate_repos(registry, projects)
    if not machine:
        identity = _current_identity(candidates)
        machine = identity.canonical
        if accepted_machines is None:
            accepted_machines = identity.accepted
    found: list[DiscoveredRepo] = []
    for candidate in candidates:
        name, path = candidate.name, candidate.path
        if not path.is_dir():
            if candidate.required:
                owners = ", ".join(candidate.required_by)
                raise ManifestError(
                    f"supplemental repo {name!r} required by {owners} is unavailable at {path}"
                )
            continue
        pkgs = packages_in_repo(
            path,
            name,
            machine,
            accepted_machines=accepted_machines,
        )
        if not pkgs:
            continue
        enabled = repo_enables_agent_machines(path)
        if require_enable and not enabled:
            continue
        found.append(DiscoveredRepo(name=name, path=path, enabled=enabled, packages=pkgs))
    user_pkgs = user_scoped_packages(machine, accepted_machines=accepted_machines)
    if user_pkgs:
        # No repo settings to check enablement against -- this source has no
        # plugin-activation concept of its own; it is inert unless the
        # currently-running agent-machines itself already applies it.
        found.append(
            DiscoveredRepo(
                name=USER_SCOPE_NAME,
                path=user_package_root(),
                enabled=True,
                packages=user_pkgs,
            )
        )
    return found


def _main(
    argv: list[str] | None = None,
    *,
    machine: str | None = None,
    accepted_machines: tuple[str, ...] | None = None,
    raw_machine: str | None = None,
) -> int:  # pragma: no cover - thin CLI glue
    if not machine:
        identity = _current_identity()
        machine = identity.canonical
        if accepted_machines is None:
            accepted_machines = identity.accepted
        if raw_machine is None:
            raw_machine = identity.raw
    repos = discover(machine, accepted_machines=accepted_machines)
    label = machine
    if raw_machine and raw_machine.casefold() != machine.casefold():
        label = f"{machine} (raw: {raw_machine})"
    print(f"machine: {label}  platform: {current_platform()}")
    if not repos:
        print("no requirement packages discovered "
              "(no adopted projects or declared supplemental repositories carry "
              ".copilot-extensions/agent-machines packages)")
        return 0
    for repo in repos:
        flag = "enabled" if repo.enabled else "not-enabled"
        print(f"  {repo.name}  [{flag}]  ({repo.path})")
        for pkg in repo.packages:
            keys = ", ".join(sorted(pkg.manage)) or "(no managed keys)"
            print(f"      package {pkg.name}: {keys}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(_main())
