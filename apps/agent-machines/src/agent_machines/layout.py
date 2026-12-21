"""Diagnose and migrate agent-machines requirement-package layouts."""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from agent_procutil import no_window_kwargs

from . import discover
from .manifest import ManifestError, load_package


@dataclass
class LayoutFinding:
    level: str
    code: str
    message: str


@dataclass
class LayoutReport:
    repo: str
    path: str
    status: str
    package_count: int = 0
    findings: list[LayoutFinding] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not any(finding.level == "error" for finding in self.findings)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["ok"] = self.ok
        return payload


@dataclass
class MigrationMove:
    source: str
    target: str


@dataclass
class MigrationResult:
    repo: str
    path: str
    status: str
    dry_run: bool
    changed: bool
    moves: list[MigrationMove] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class GitUnavailableError(ManifestError):
    """Git is required to resolve a repository-local reconciliation scope."""


class NotGitRepositoryError(ManifestError):
    """The selected path exists but is not contained by a Git repository."""


class GitProbeError(ManifestError):
    """Git could not determine whether the selected path is in a repository."""


def _legacy_moves(repo_path: Path, repo_name: str) -> list[tuple[Path, Path]]:
    structured_legacy = repo_path / discover.LEGACY_MACHINE_STATE_ROOT
    flat_legacy = repo_path / discover.RETIRED_MACHINE_STATE_DIR
    if structured_legacy.exists() and flat_legacy.exists():
        raise ManifestError(
            f"refusing migration with both {structured_legacy} and {flat_legacy} present"
        )

    legacy = structured_legacy if structured_legacy.exists() else flat_legacy
    if legacy.exists() and not legacy.is_dir():
        raise ManifestError(f"{legacy}: legacy package path is not a directory")
    if not legacy.exists():
        return []

    root = repo_path / discover.MACHINE_STATE_ROOT
    moves: list[tuple[Path, Path]] = []
    target_names: dict[str, Path] = {}

    if legacy == structured_legacy:
        discover._validate_canonical_root(legacy)
        for entry in sorted(legacy.iterdir()):
            target = root / entry.name
            folded = str(target).casefold()
            if folded in target_names:
                raise ManifestError(
                    f"{entry}: migration target collides with {target_names[folded]}"
                )
            if target.exists():
                raise ManifestError(f"{target}: migration target already exists")
            target_names[folded] = entry
            moves.append((entry, target))
        return moves

    package_names: dict[str, Path] = {}
    for entry in sorted(legacy.iterdir()):
        if not entry.is_file():
            raise ManifestError(
                f"{entry}: legacy migration supports direct YAML files and README.md only"
            )
        if entry.suffix.casefold() in {".yaml", ".yml"}:
            package = load_package(entry, source_repo=repo_name)
            if package.name in package_names:
                raise ManifestError(
                    f"{entry}: package {package.name!r} duplicates "
                    f"{package_names[package.name]}; canonical packages require "
                    "unique names"
                )
            package_names[package.name] = entry
            target = root / discover.ALL_PACKAGES_DIR / entry.name
        elif entry.name.casefold() == "readme.md":
            target = root / "README.md"
        else:
            raise ManifestError(
                f"{entry}: unsupported legacy entry; move or remove it before migration"
            )
        folded = str(target).casefold()
        if folded in target_names:
            raise ManifestError(
                f"{entry}: migration target collides with {target_names[folded]}"
            )
        if target.exists():
            raise ManifestError(f"{target}: migration target already exists")
        target_names[folded] = entry
        moves.append((entry, target))
    return moves


def inspect_repo_layout(
    repo_path: Path,
    repo_name: str,
    machine: str,
    accepted_machines: tuple[str, ...] | None = None,
) -> LayoutReport:
    repo_path = repo_path.expanduser().absolute()
    root = repo_path / discover.MACHINE_STATE_ROOT
    structured_legacy = repo_path / discover.LEGACY_MACHINE_STATE_ROOT
    legacy = repo_path / discover.RETIRED_MACHINE_STATE_DIR
    findings: list[LayoutFinding] = []

    if root.exists() and not root.is_dir():
        return LayoutReport(
            repo_name,
            str(repo_path),
            "malformed",
            findings=[LayoutFinding(
                "error", "invalid-layout", f"{root}: canonical package path is not a directory"
            )],
        )
    if legacy.exists() and not legacy.is_dir():
        return LayoutReport(
            repo_name,
            str(repo_path),
            "malformed",
            findings=[LayoutFinding(
                "error", "invalid-layout", f"{legacy}: legacy package path is not a directory"
            )],
        )
    if structured_legacy.exists() and not structured_legacy.is_dir():
        return LayoutReport(
            repo_name,
            str(repo_path),
            "malformed",
            findings=[LayoutFinding(
                "error", "invalid-layout", f"{structured_legacy}: legacy package path is not a directory"
            )],
        )

    if root.is_dir():
        mixed = structured_legacy.is_dir() or legacy.is_dir()
        if mixed:
            findings.append(LayoutFinding(
                "error",
                "mixed-layout",
                f"legacy package roots are ignored because {root} exists; finish or revert the migration",
            ))
        try:
            packages = discover.packages_in_repo(
                repo_path,
                repo_name,
                machine,
                accepted_machines=accepted_machines,
            )
        except ManifestError as exc:
            findings.append(LayoutFinding("error", "invalid-layout", str(exc)))
            packages = []
        if mixed:
            status = "mixed"
        else:
            status = (
                "canonical"
                if not any(f.level == "error" for f in findings)
                else "malformed"
            )
        return LayoutReport(
            repo_name, str(repo_path), status, len(packages), findings
        )

    if structured_legacy.is_dir() and legacy.is_dir():
        return LayoutReport(
            repo_name,
            str(repo_path),
            "mixed",
            findings=[LayoutFinding(
                "error",
                "mixed-layout",
                f"{structured_legacy} and {legacy} coexist; finish or revert the migration",
            )],
        )

    if structured_legacy.is_dir():
        try:
            packages = discover.packages_in_repo(
                repo_path,
                repo_name,
                machine,
                accepted_machines=accepted_machines,
            )
        except ManifestError as exc:
            return LayoutReport(
                repo_name,
                str(repo_path),
                "malformed",
                0,
                [LayoutFinding("error", "legacy-not-migratable", str(exc))],
            )
        findings.append(LayoutFinding(
            "advisory",
            "legacy-layout",
            f"run `agent-machines migrate --repo {repo_name}` to preview migration",
        ))
        return LayoutReport(
            repo_name, str(repo_path), "legacy", len(packages), findings
        )

    if legacy.is_dir():
        # Discovery no longer reads the retired flat directory; its packages
        # stay unapplied until they move to the canonical root.
        try:
            moves = _legacy_moves(repo_path, repo_name)
        except ManifestError as exc:
            findings.append(LayoutFinding(
                "error",
                "retired-layout",
                f"{legacy} is no longer read; {exc}; move its packages to "
                f"{root / discover.ALL_PACKAGES_DIR} manually",
            ))
        else:
            if moves:
                findings.append(LayoutFinding(
                    "error",
                    "retired-layout",
                    f"{legacy} is no longer read; run `agent-machines migrate "
                    f"--repo {repo_name}` to move its packages to {root}",
                ))
            else:
                findings.append(LayoutFinding(
                    "advisory",
                    "empty-retired-layout",
                    f"{legacy} is empty and no longer read; remove it",
                ))
        return LayoutReport(repo_name, str(repo_path), "retired", 0, findings)

    return LayoutReport(repo_name, str(repo_path), "absent")


def _adopted_repos(
    registry: dict[str, Any] | None = None,
    projects: dict[str, Any] | None = None,
) -> list[discover.RepoCandidate]:
    return discover.candidate_repos(registry, projects)


def resolve_repo(
    value: str,
    registry: dict[str, Any] | None = None,
    projects: dict[str, Any] | None = None,
) -> tuple[str, Path]:
    for candidate in _adopted_repos(registry, projects):
        if candidate.name.casefold() == value.casefold():
            name, path = candidate.name, candidate.path
            if not path.is_dir():
                raise ManifestError(f"registered repo {name!r} is unavailable at {path}")
            return name, path
    directory = Path(value).expanduser()
    if directory.is_dir():
        return directory.resolve().name, directory.resolve()
    raise ManifestError(
        f"repo {value!r} is neither a directory nor an adopted project name"
    )


def _require_git() -> str:
    git = shutil.which("git")
    if git is None:
        raise GitUnavailableError(
            "git is required to infer repository scope from a path; install Git, "
            "pass --repo <registered-name>, or pass --all-projects"
        )
    return git


def _git_path(repo_path: Path, argument: str, *, git: str | None = None) -> Path | None:
    if git is None:
        git = _require_git()
    context = f"Git could not resolve {argument} at {repo_path}"
    hint = "pass --repo <name-or-path> or --all-projects"
    try:
        result = subprocess.run(  # noqa: S603 - resolved executable, fixed argv
            [git, "-C", str(repo_path), "rev-parse", argument],
            capture_output=True,
            text=True,
            timeout=5,
            env={**os.environ, "LC_ALL": "C", "LANG": "C", "LANGUAGE": "C"},
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitProbeError(f"{context}: {exc}; {hint}") from exc
    if result.returncode != 0:
        detail = (result.stderr or "").strip()
        diagnostic = detail.casefold()
        # A bad explicit GIT_DIR also reports "not a git repository", followed by its path.
        if (
            argument == "--show-toplevel"
            and result.returncode == 128
            and (
                diagnostic == "fatal: not a git repository"
                or diagnostic.startswith("fatal: not a git repository (or any ")
            )
        ):
            return None
        raise GitProbeError(
            f"{context} (exit {result.returncode}): {detail or 'no stderr'}; {hint}"
        )
    output = result.stdout.strip()
    if not output:
        raise GitProbeError(f"{context}: Git returned an empty path; {hint}")
    path = Path(output)
    if not path.is_absolute():
        path = repo_path / path
    return path.resolve()


def resolve_cwd_repo(
    cwd: Path | None = None,
    registry: dict[str, Any] | None = None,
    projects: dict[str, Any] | None = None,
) -> tuple[str, Path, Path]:
    """Resolve the package-owning repository containing ``cwd``.

    Registered linked worktrees match their anchor by Git common-directory
    identity, while a standalone repository falls back to its Git top-level
    directory and basename.
    """
    current = (cwd or Path.cwd()).resolve()
    git = _require_git()
    top_level = _git_path(current, "--show-toplevel", git=git)
    if top_level is None:
        raise NotGitRepositoryError(
            f"{current} is not inside a Git repository; pass --repo "
            "<name-or-path> or --all-projects"
        )
    current_common = _git_path(top_level, "--git-common-dir", git=git)
    current_anchor = (
        current_common.parent
        if current_common is not None and current_common.name.casefold() == ".git"
        else None
    )
    for candidate in discover.registered_repos(registry):
        candidate_path = candidate.path.resolve()
        if current_anchor is not None and candidate_path == current_anchor:
            return candidate.name, top_level, candidate.path.resolve()
        if candidate_path == top_level:
            return candidate.name, top_level, candidate.path.resolve()
    return top_level.name, top_level, top_level


def inspect_layouts(
    machine: str,
    repo: str | None = None,
    registry: dict[str, Any] | None = None,
    projects: dict[str, Any] | None = None,
    accepted_machines: tuple[str, ...] | None = None,
) -> list[LayoutReport]:
    if repo:
        name, path = resolve_repo(repo, registry, projects)
        return [inspect_repo_layout(path, name, machine, accepted_machines)]

    reports: list[LayoutReport] = []
    for candidate in _adopted_repos(registry, projects):
        name, path = candidate.name, candidate.path
        if not path.is_dir():
            required = candidate.required
            owners = ", ".join(candidate.required_by)
            reports.append(LayoutReport(
                name,
                str(path),
                "unavailable",
                findings=[LayoutFinding(
                    "error" if required else "advisory",
                    "supplemental-repo-unavailable" if required else "repo-unavailable",
                    (
                        f"supplemental repo required by {owners} does not exist: {path}"
                        if required
                        else f"registered repo path does not exist: {path}"
                    ),
                )],
            ))
            continue
        reports.append(
            inspect_repo_layout(path, name, machine, accepted_machines)
        )
    return reports


def migrate_repo_layout(
    repo_path: Path,
    repo_name: str,
    *,
    apply: bool = False,
) -> MigrationResult:
    repo_path = repo_path.expanduser().absolute()
    root = repo_path / discover.MACHINE_STATE_ROOT
    structured_legacy = repo_path / discover.LEGACY_MACHINE_STATE_ROOT
    legacy = repo_path / discover.RETIRED_MACHINE_STATE_DIR

    if root.exists() and not root.is_dir():
        raise ManifestError(f"{root}: canonical package path is not a directory")
    if root.exists():
        if structured_legacy.exists() or legacy.exists():
            raise ManifestError(
                f"refusing mixed-layout migration: {root} coexists with legacy package roots"
            )
        return MigrationResult(
            repo_name, str(repo_path), "already-canonical", not apply, False
        )
    if not structured_legacy.exists() and not legacy.exists():
        return MigrationResult(
            repo_name, str(repo_path), "no-layout", not apply, False
        )

    planned = _legacy_moves(repo_path, repo_name)
    legacy_root = structured_legacy if structured_legacy.exists() else legacy
    moves = [MigrationMove(str(source), str(target)) for source, target in planned]
    if not planned:
        return MigrationResult(
            repo_name, str(repo_path), "no-layout", not apply, False
        )
    if not apply:
        return MigrationResult(
            repo_name, str(repo_path), "would-migrate", True, True, moves
        )

    completed: list[tuple[Path, Path]] = []
    try:
        root.mkdir(parents=True, exist_ok=False)
        for source, target in planned:
            if target.exists():
                raise FileExistsError(f"migration target appeared during apply: {target}")
            target.parent.mkdir(parents=True, exist_ok=True)
            source.replace(target)
            completed.append((source, target))
        legacy_root.rmdir()
    except OSError as exc:
        rollback_errors: list[str] = []
        for source, target in reversed(completed):
            try:
                source.parent.mkdir(parents=True, exist_ok=True)
                target.replace(source)
            except OSError as rollback_exc:
                rollback_errors.append(str(rollback_exc))
        cleanup = sorted(
            {target.parent for _, target in planned} | {root},
            key=lambda path: len(path.parts),
            reverse=True,
        )
        for directory in cleanup:
            try:
                if directory.exists() and not any(directory.iterdir()):
                    directory.rmdir()
            except OSError as rollback_exc:
                rollback_errors.append(str(rollback_exc))
        detail = f"; rollback failures: {'; '.join(rollback_errors)}" if rollback_errors else ""
        raise ManifestError(f"migration failed: {exc}{detail}") from exc

    return MigrationResult(
        repo_name, str(repo_path), "migrated", False, True, moves
    )
