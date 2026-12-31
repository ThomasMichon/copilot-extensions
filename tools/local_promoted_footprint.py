#!/usr/bin/env python3
"""Atomically produce a validated local promoted-footprint folder from a Git commit.

Composes strictly from committed Git objects through the canonical version-preserving
promotion and wheel-building owners without mutating tracked source version files or
publishing Git refs/tags.
"""
from __future__ import annotations

import argparse
from collections.abc import Iterable
from contextlib import redirect_stdout
from datetime import datetime, timezone
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time
from typing import Any, Protocol, cast
import uuid

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

_TOOLS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TOOLS_DIR.parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import _local_promoted_footprint_fs as _fs
import _local_promoted_footprint_liveness as _liveness
import _local_promoted_footprint_prune as _prune
from _local_promoted_footprint_fs import (
    DEFAULT_RETAIN_SECONDS as _DEFAULT_RETAIN_SECONDS,
    INSTALL_SOURCE_NAME as _INSTALL_SOURCE_NAME,
    LOCAL_KIND as _LOCAL_KIND,
    LocalPromotionError as LocalPromotionError,
    MANIFEST_NAME as _MANIFEST_NAME,
    MANIFEST_SCHEMA as _MANIFEST_SCHEMA,
    MANIFEST_VERSION as _MANIFEST_VERSION,
    OWNER_MARKER_NAME as _OWNER_MARKER_NAME,
    SOURCE_DIR as _SOURCE_DIR,
    WHEELS_DIR as _WHEELS_DIR,
    hold_footprint_lease as hold_footprint_lease,
    hold_generation_lease as hold_generation_lease,
)
import _local_promoted_footprint_publish as _publish_fp
import _local_promoted_marketplace as _marketplace
from _local_promoted_marketplace import MARKETPLACE_DIR as _MARKETPLACE_DIR
import application_roster
import local_install_source
import prepare_runtime_source as preparation
import published_application
import source_preparation_process
from source_preparation_process import procutil_module
from standalone_python_artifacts import COMPONENTS

_SHA40 = re.compile(r"[0-9a-f]{40}")
_SHA256_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_APP_NAME_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_NATIVE_CLEANUP_SECONDS = 60.0
_RETAINED_CLEANUP: list[BaseException] = []


class _PromotedFootprintModule(Protocol):
    PromotedFootprintError: type[Exception]

    def validate_local_manifest(self, manifest: dict[str, Any]) -> dict[str, Any]: ...

    def validate_promoted_directory(
        self, directory: Path, *, deadline: float | None = None,
    ) -> dict[str, Any]: ...


def _promoted_footprint() -> _PromotedFootprintModule:
    existing = sys.modules.get("worktree_manager.promoted_footprint")
    if existing is not None:
        return cast(_PromotedFootprintModule, existing)
    path = _REPO_ROOT / "worktree-manager" / "src" / "worktree_manager" / "promoted_footprint.py"
    spec = importlib.util.spec_from_file_location("_local_promoted_footprint_validator", path)
    if spec is None or spec.loader is None:
        raise LocalPromotionError(f"Promoted-footprint validator is unavailable: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return cast(_PromotedFootprintModule, module)


def _rename_directory(source: Path, destination: Path, *, deadline: float | None) -> None:
    _fs.rename_directory(source, destination, deadline=deadline)


def _replace_selector(source: Path, destination: Path) -> None:
    _fs.replace_selector(source, destination)


def _resolve_checkout(source_checkout: Path, *, deadline: float) -> Path:
    checkout = source_checkout.resolve(strict=True)
    toplevel = Path(
        preparation._git(checkout, "rev-parse", "--show-toplevel", deadline=deadline)
    ).resolve(strict=True)
    if toplevel != checkout:
        raise LocalPromotionError(
            f"--source-checkout must name the exact Git checkout root: {source_checkout}"
        )
    return checkout


def _resolve_commit_ref(repository: Path, ref: str, *, label: str, deadline: float) -> str:
    if not isinstance(ref, str) or not ref or ref != ref.strip():
        raise LocalPromotionError(f"Invalid {label} reference: {ref!r}")
    sha = preparation._git(
        repository, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}",
        deadline=deadline,
    )
    if _SHA40.fullmatch(sha) is None:
        raise LocalPromotionError(f"{label} did not resolve to a 40-char commit SHA: {ref!r}")
    return sha


def _resolve_main_seed(repository: Path, main_seed: str | None, *, deadline: float) -> str:
    if main_seed is not None:
        return _resolve_commit_ref(repository, main_seed, label="--main-seed", deadline=deadline)
    output = preparation._git(
        repository, "for-each-ref", "--format=%(refname) %(objectname)",
        "refs/remotes/origin/main", "refs/heads/main",
        deadline=deadline,
    )
    refs: dict[str, str] = {}
    for line in output.splitlines():
        name, _, sha = line.partition(" ")
        if name and _SHA40.fullmatch(sha):
            refs[name] = sha
    for preferred in ("refs/remotes/origin/main", "refs/heads/main"):
        if preferred in refs:
            return refs[preferred]
    raise LocalPromotionError(
        "Cannot resolve --main-seed (neither refs/remotes/origin/main nor refs/heads/main exists)"
    )


def discover_commit_roster(
    repository: Path, commit: str, requested_apps: tuple[str, ...] | None, *, deadline: float,
) -> tuple[tuple[str, ...], tuple[str, ...], dict[str, application_roster.Source]]:
    """Read declared apps and their first-party component closure strictly from ``commit``."""
    listed = preparation._git(repository, "ls-tree", "-r", "--name-only", commit, deadline=deadline)
    declarations = [
        path for path in listed.splitlines()
        if path.endswith("/application-source.json")
        and path.count("/") in (1, 2)
        and path.split("/", 1)[0] not in {"apps", "tools"}
    ]
    with tempfile.TemporaryDirectory(prefix="ce-local-promote-roster-") as temporary:
        tree = Path(temporary)
        for declaration in declarations:
            preparation._remaining(deadline)
            directory = declaration.rsplit("/", 1)[0]
            for relative in (declaration, f"{directory}/pyproject.toml"):
                try:
                    text = preparation._git(
                        repository, "show", f"{commit}:{relative}", deadline=deadline,
                    )
                except preparation.SourcePreparationError:
                    continue
                target = tree / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
        sources = application_roster.discover(tree)
        if not sources:
            raise LocalPromotionError(
                f"Commit {commit[:12]} declares no applications (missing application-source.json)"
            )
        if requested_apps:
            if len(set(requested_apps)) != len(requested_apps):
                raise LocalPromotionError("Duplicate --app names are not allowed")
            invalid = [app for app in requested_apps if _APP_NAME_RE.fullmatch(app) is None]
            if invalid:
                raise LocalPromotionError(f"Invalid --app name(s): {', '.join(invalid)}")
            unknown = [app for app in requested_apps if app not in sources]
            if unknown:
                raise LocalPromotionError(
                    f"Commit {commit[:12]} declares no application(s): {', '.join(unknown)}"
                )
            selected_apps = tuple(sorted(requested_apps))
        else:
            selected_apps = tuple(sorted(sources))
        if not 0 < len(selected_apps) <= 64:
            raise LocalPromotionError(
                f"Selected application roster size ({len(selected_apps)}) must be within 1..64"
            )
        closure_components = application_roster.components(tree, selected_apps)
        return selected_apps, closure_components, sources


def _verify_directory_identity(
    directory: Path,
    *,
    plugin: str,
    source_commit: str,
    source_tree: str,
    deadline: float,
    expected_document: dict[str, Any] | None = None,
) -> None:
    """Verify canonical source identity, assembly digest, and absence of uncovered files."""
    preparation._remaining(deadline)
    _fs.ordinary(directory)
    if not directory.is_dir():
        raise LocalPromotionError(f"Promoted payload directory is missing: {directory}")
    _fs.ordinary_tree(directory, deadline=deadline)
    owner, fingerprints = published_application._identity_owner()
    try:
        published_application._refuse_uncovered(plugin, directory, owner)
        pyproject = directory / "pyproject.toml"
        runtime_source = directory / "runtime-source.json"
        if not pyproject.is_file():
            raise LocalPromotionError(f"Promoted payload {plugin} is missing pyproject.toml")
        if not runtime_source.is_file():
            raise LocalPromotionError(f"Promoted payload {plugin} is missing runtime-source.json")
        metadata = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        project_table = metadata.get("project")
        version = project_table.get("version") if isinstance(project_table, dict) else None
        if not isinstance(version, str) or not version:
            raise LocalPromotionError(f"Promoted payload {plugin} pyproject.toml lacks [project].version")
        document = json.loads(runtime_source.read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            raise LocalPromotionError(f"Promoted payload {plugin} runtime-source.json is not a JSON object")
        if expected_document is not None and document != expected_document:
            raise LocalPromotionError(
                f"Promoted payload {plugin} runtime-source.json differs from install-source.json"
            )
        identity = owner.parse_source_identity(document, package_version=version, plugin=plugin)
        if (identity.source_commit, identity.source_tree) != (source_commit, source_tree):
            raise LocalPromotionError(
                f"Promoted payload {plugin} does not bind to {source_commit[:12]}"
            )
        digest = owner.assembly_hash(
            directory,
            native_path=fingerprints.native_path,
            fingerprint=fingerprints.fingerprint_source,
        )
    except LocalPromotionError:
        raise
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise LocalPromotionError(
            f"Promoted payload {plugin} failed source-identity verification: {error}"
        ) from error
    if digest != identity.assembly_hash:
        raise LocalPromotionError(
            f"Promoted payload {plugin} assembly digest mismatch: {digest} != {identity.assembly_hash}"
        )


def _verify_install_source_wheels(
    root: Path, install_source: dict[str, Any], *, deadline: float,
) -> None:
    projects = install_source.get("projects")
    if not isinstance(projects, dict) or not projects:
        raise LocalPromotionError("install-source.json has no built projects")
    for key, project in projects.items():
        preparation._remaining(deadline)
        if not isinstance(project, dict):
            raise LocalPromotionError(f"install-source.json project {key!r} is malformed")
        wheels_rel = project.get("wheels")
        artifact = project.get("artifact")
        if not isinstance(wheels_rel, str) or not wheels_rel or not isinstance(artifact, dict):
            raise LocalPromotionError(f"install-source.json project {key!r} lacks wheel metadata")
        rows = artifact.get("wheels")
        if not isinstance(rows, list) or not rows:
            raise LocalPromotionError(f"install-source.json project {key!r} has no wheels")
        for row in rows:
            if (
                not isinstance(row, dict)
                or not isinstance(row.get("filename"), str)
                or not isinstance(row.get("sha256"), str)
                or _SHA256_DIGEST.fullmatch(row["sha256"]) is None
            ):
                raise LocalPromotionError(f"install-source.json project {key!r} has invalid wheel row")
            wheel_path = _fs.relative_member(
                root, f"{wheels_rel}/{row['filename']}", label=f"wheel {row['filename']}",
            )
            if not wheel_path.is_file():
                raise LocalPromotionError(f"Missing promoted wheel: {wheel_path}")
            actual = _fs.sha256_file(wheel_path, deadline=deadline)
            if actual != row["sha256"]:
                raise LocalPromotionError(
                    f"Promoted wheel digest mismatch for {row['filename']}: {actual} != {row['sha256']}"
                )


def _project_key_for_component(component: str) -> str:
    if component == "worktree-manager":
        return "worktree-manager"
    if component in COMPONENTS:
        return f"standalone:{component}"
    return component


def _verify_generation_contents(
    gen_root: Path,
    *,
    selected_apps: tuple[str, ...],
    expected_project_keys: frozenset[str],
    source_commit: str,
    source_tree: str,
    deadline: float,
) -> dict[str, Any]:
    """Verify source/, full closure project payloads, copied apps/<app>/, and all wheels."""
    preparation._remaining(deadline)
    for forbidden in (gen_root / ".changefiles", gen_root / _SOURCE_DIR / ".changefiles"):
        if os.path.lexists(forbidden):
            raise LocalPromotionError(
                f"Promoted footprint unexpectedly contains .changefiles: {forbidden}"
            )
    source_dir = gen_root / _SOURCE_DIR
    _fs.ordinary(source_dir)
    if not source_dir.is_dir():
        raise LocalPromotionError(f"Promoted footprint is missing source directory: {source_dir}")
    install_source_path = gen_root / _INSTALL_SOURCE_NAME
    _fs.ordinary(install_source_path)
    if not install_source_path.is_file():
        raise LocalPromotionError(f"Promoted footprint is missing {_INSTALL_SOURCE_NAME}")
    try:
        install_source = json.loads(install_source_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise LocalPromotionError(f"Invalid {_INSTALL_SOURCE_NAME}: {error}") from error
    if (
        not isinstance(install_source, dict)
        or install_source.get("source_commit") != source_commit
        or install_source.get("source_tree") != source_tree
    ):
        raise LocalPromotionError(f"{_INSTALL_SOURCE_NAME} does not match {source_commit[:12]}")
    _verify_install_source_wheels(gen_root, install_source, deadline=deadline)
    projects = install_source["projects"]
    missing = expected_project_keys - set(projects)
    if missing:
        raise LocalPromotionError(
            f"{_INSTALL_SOURCE_NAME} is missing closure project(s): {', '.join(sorted(missing))}"
        )
    for key in sorted(expected_project_keys):
        project = projects[key]
        if key == "composition:core":
            continue
        payload_dir = _fs.relative_member(
            gen_root, project.get("payload"), label=f"project {key!r} payload",
        )
        source_doc = project.get("source")
        if not isinstance(source_doc, dict):
            raise LocalPromotionError(
                f"{_INSTALL_SOURCE_NAME} project {key!r} is missing source identity metadata"
            )
        component = key.split(":", 1)[1] if key.startswith("standalone:") else key
        _verify_directory_identity(
            payload_dir,
            plugin=component,
            source_commit=source_commit,
            source_tree=source_tree,
            deadline=deadline,
            expected_document=source_doc,
        )
    for app in selected_apps:
        _verify_directory_identity(
            gen_root / "apps" / app,
            plugin=app,
            source_commit=source_commit,
            source_tree=source_tree,
            deadline=deadline,
        )
    return install_source


def _existing_matches(
    output: Path, *, source_commit: str, source_tree: str, main_seed: str,
    selected_apps: tuple[str, ...], closure_components: tuple[str, ...],
    expected_project_keys: frozenset[str],
    expected_marketplace_plugins: tuple[tuple[str, str], ...] | None,
    source_policy: str, min_age_days: int | None, deadline: float,
) -> dict[str, Any] | None:
    if not os.path.lexists(output):
        return None
    validator = _promoted_footprint()
    try:
        validated = validator.validate_promoted_directory(output, deadline=deadline)
    except (validator.PromotedFootprintError, OSError):
        preparation._remaining(deadline)
        return None
    if validated.get("kind") != _LOCAL_KIND:
        return None
    manifest = validated.get("manifest")
    if not isinstance(manifest, dict):
        return None
    # Constant-target layout has no generation_dir; legacy generation-backed folders rebuild once to migrate.
    if manifest.get("generation_dir") is not None:
        return None
    composition_tree = manifest.get("composition_tree")
    if not isinstance(composition_tree, str) or _SHA40.fullmatch(composition_tree) is None:
        return None
    expected_marketplace_dir = (
        _MARKETPLACE_DIR if expected_marketplace_plugins is not None else None
    )
    if (
        manifest.get("source_commit") != source_commit
        or manifest.get("source_tree") != source_tree
        or manifest.get("main_seed") != main_seed
        or manifest.get("apps") != list(selected_apps)
        or manifest.get("components") != list(closure_components)
        or manifest.get("source_policy") != source_policy
        or manifest.get("min_age_days") != min_age_days
        or manifest.get("install_source") != _INSTALL_SOURCE_NAME
        or manifest.get("wheels_dir") != _WHEELS_DIR
        or manifest.get("source_dir") != _SOURCE_DIR
        or manifest.get("marketplace_dir") != expected_marketplace_dir
        or manifest.get("persistent_marketplace_dir") is not None
    ):
        return None
    try:
        _verify_generation_contents(
            output,
            selected_apps=selected_apps,
            expected_project_keys=expected_project_keys,
            source_commit=source_commit,
            source_tree=source_tree,
            deadline=deadline,
        )
        _marketplace.verify_marketplace(
            output,
            source_commit=source_commit,
            source_tree=source_tree,
            composition_tree=composition_tree,
            expected_plugins=expected_marketplace_plugins,
            deadline=deadline,
        )
    except (OSError, ValueError, LocalPromotionError, validator.PromotedFootprintError):
        preparation._remaining(deadline)
        return None
    return manifest


def _strip_build_residue(payload_dir: Path) -> None:
    """Remove transient setuptools/bytecode residue left inside a built source payload."""
    if not payload_dir.is_dir() or payload_dir.is_symlink():
        return
    for root_str, directories, files in os.walk(payload_dir, topdown=True, followlinks=False):
        current = Path(root_str)
        is_project_root = (current / "pyproject.toml").is_file()
        for name in list(directories):
            if (
                name == "__pycache__"
                or name.endswith(".egg-info")
                or (is_project_root and name in {"build", "dist"})
            ):
                shutil.rmtree(current / name, ignore_errors=True)
                directories.remove(name)
        for name in files:
            if name.endswith((".pyc", ".pyo")):
                (current / name).unlink(missing_ok=True)


def _copy_published_apps(
    staged: Path, selected_apps: tuple[str, ...], *,
    source_commit: str, source_tree: str, deadline: float,
) -> None:
    apps_root = staged / "apps"
    apps_root.mkdir(mode=0o700)
    for app in selected_apps:
        preparation._remaining(deadline)
        emitted = staged / _SOURCE_DIR / "apps" / app
        _verify_directory_identity(
            emitted,
            plugin=app,
            source_commit=source_commit,
            source_tree=source_tree,
            deadline=deadline,
        )
        shutil.copytree(emitted, apps_root / app, symlinks=False)


def _selector_confirms_unpublished(
    target: Path, temp_manifest_identity: tuple[int, int] | None,
) -> bool:
    """True only when on-disk selector state proves our staged selector did NOT take effect."""
    if temp_manifest_identity is None:
        return True
    manifest_path = target / _MANIFEST_NAME
    if not os.path.lexists(manifest_path):
        return True
    try:
        info = manifest_path.lstat()
    except OSError:
        return False
    return (info.st_dev, info.st_ino) != temp_manifest_identity


def _discard_staging(staged: Path, *, error: BaseException | None) -> None:
    if error is not None and source_preparation_process._cleanup_unconfirmed(error):
        for item in _find_cleanup_errors(error):
            try:
                setattr(item, "_retained_staging_path", staged)
            except (AttributeError, TypeError):
                pass
        if os.path.lexists(staged):
            print(
                f"Failed local promotion staging retained at {staged} until native cleanup settles",
                file=sys.stderr,
            )
        else:
            _prune.release_staging_cleanup_guard(staged)
        return
    # Native cleanup is settled (or never unsettled); release guard even if scratch removal fails.
    _prune.release_staging_cleanup_guard(staged)
    if not os.path.lexists(staged):
        return
    try:
        info = staged.lstat()
        if not procutil_module("scratch").remove_scratch(
            staged, expected_directory_identity=(info.st_dev, info.st_ino),
        ):
            print(f"Failed local promotion staging remains at {staged}", file=sys.stderr)
    except OSError:
        shutil.rmtree(staged, ignore_errors=True)


def promote_local(
    source_checkout: Path,
    output: Path,
    *,
    commit: str = "HEAD",
    main_seed: str | None = None,
    apps: tuple[str, ...] | None = None,
    source_policy: str = "governed",
    min_age_days: int | None = None,
    uv: str | Path | None = None,
    deadline: float | None = None,
    force: bool = False,
    retain_retired_seconds: float = _DEFAULT_RETAIN_SECONDS,
    protect_backups: tuple[Path, ...] = (),
    protected_generations: Iterable[str] | None = None,
    retain_backups: int = 2,
) -> dict[str, Any]:
    """Promote ``commit`` from ``source_checkout`` into a validated constant-target footprint folder."""
    effective_deadline = time.monotonic() + 1800.0 if deadline is None else deadline
    preparation._remaining(effective_deadline)
    if (
        isinstance(retain_retired_seconds, bool)
        or not isinstance(retain_retired_seconds, (int, float))
        or not math.isfinite(retain_retired_seconds)
        or retain_retired_seconds < 0
    ):
        raise LocalPromotionError("retain_retired_seconds must be a finite non-negative number")
    if type(retain_backups) is not int or retain_backups < 0:
        raise LocalPromotionError("retain_backups must be a non-negative integer")
    try:
        normalized_protected = _liveness.normalize_protected_generations(protected_generations)
    except ValueError as error:
        raise LocalPromotionError(str(error)) from error
    if source_policy not in {"governed", "seasoned-public"}:
        raise LocalPromotionError(f"Unsupported source_policy: {source_policy!r}")
    if source_policy == "governed" and min_age_days is not None:
        raise LocalPromotionError("--min-age-days requires --source-policy seasoned-public")
    if min_age_days is not None and (type(min_age_days) is not int or min_age_days < 0):
        raise LocalPromotionError("--min-age-days must be a non-negative integer")

    repository = _resolve_checkout(source_checkout, deadline=effective_deadline)
    target = output.absolute()
    _fs.ordinary(target)
    if (
        target == repository
        or target.is_relative_to(repository)
        or repository.is_relative_to(target)
    ):
        raise LocalPromotionError(
            "--output must be outside --source-checkout and must not enclose it"
        )
    if not target.parent.exists():
        preparation._private_output_directory(target.parent)
    else:
        permissions = procutil_module("python_cache_permissions")
        permissions.check(target.parent, ancestor=True)
        permissions.check_ancestors(target.parent)

    resolved_commit = _resolve_commit_ref(
        repository, commit, label="--commit", deadline=effective_deadline,
    )
    source_tree = preparation._git(
        repository, "rev-parse", "--verify", "--end-of-options", f"{resolved_commit}^{{tree}}",
        deadline=effective_deadline,
    )
    resolved_main_seed = _resolve_main_seed(
        repository, main_seed, deadline=effective_deadline,
    )
    selected_apps, closure_components, sources = discover_commit_roster(
        repository, resolved_commit, apps, deadline=effective_deadline,
    )
    expected_project_keys = frozenset(
        _project_key_for_component(component) for component in closure_components
    )
    expected_marketplace_plugins = _marketplace.discover_expected_plugins(
        repository, resolved_commit, deadline=effective_deadline,
    )

    lock_path = target.parent / f".{target.name}.promote.lock"
    with _fs.promotion_lock(lock_path, deadline=effective_deadline):
        _fs.assert_safe_replace_target(target)
        if not force:
            existing = _existing_matches(
                target,
                source_commit=resolved_commit,
                source_tree=source_tree,
                main_seed=resolved_main_seed,
                selected_apps=selected_apps,
                closure_components=closure_components,
                expected_project_keys=expected_project_keys,
                expected_marketplace_plugins=expected_marketplace_plugins,
                source_policy=source_policy,
                min_age_days=min_age_days,
                deadline=effective_deadline,
            )
            if existing is not None:
                _publish_fp.repair_windows_footprint_acls(target, deadline=effective_deadline)
                _fs.prune_inactive_entries(
                    target, active_generation=None, retain_retired_seconds=retain_retired_seconds,
                    protected_generations=normalized_protected,
                    deadline=min(effective_deadline, time.monotonic() + 30.0),
                )
                _fs.prune_backups(
                    target, retain_count=retain_backups,
                    retain_retired_seconds=retain_retired_seconds, protect=protect_backups,
                )
                _prune.prune_sibling_staging_and_temps(
                    target, retain_retired_seconds=retain_retired_seconds,
                )
                return {"action": "unchanged", "output": str(target), "manifest": existing}

        resolved_uv = str(uv) if uv is not None else shutil.which("uv")
        if not resolved_uv:
            raise LocalPromotionError("Local promoted-footprint build requires uv on PATH or --uv")

        projects = tuple(
            f"standalone:{component}" if component in COMPONENTS else component
            for component in closure_components
        )
        # Stage outside target so an interrupted or failed build never pollutes target.
        # Establish the durable cleanup-pending guard before launching any native work.
        staged = target.parent / f".{target.name}.staging-{uuid.uuid4().hex[:12]}"
        _prune.acquire_staging_cleanup_guard(staged)
        created_target = False
        created_owner_marker = False
        temp_manifest: Path | None = None
        temp_manifest_identity: tuple[int, int] | None = None
        mirror_txn: _publish_fp.ConstantTargetTransaction | None = None
        retained_paths: list[Path] = []
        published = False
        failure: BaseException | None = None
        try:
            record = local_install_source.compose(
                repository, resolved_commit, resolved_main_seed, staged,
                finalized_main=False, deadline=effective_deadline,
                projects=projects, published_applications=True,
            )
            composition = record.get("composition")
            composition_tree = composition.get("tree") if isinstance(composition, dict) else None
            if not isinstance(composition_tree, str) or _SHA40.fullmatch(composition_tree) is None:
                raise LocalPromotionError("Composition did not record a valid composition_tree")

            built_record = local_install_source.build_projects(
                staged, record, projects=projects, source_policy=source_policy,
                min_age_days=min_age_days, uv=resolved_uv, deadline=effective_deadline,
            )
            build_tools = staged / "build-tools"
            if os.path.lexists(build_tools):
                shutil.rmtree(build_tools)
            for project_key, project_meta in built_record.get("projects", {}).items():
                if project_key == "composition:core" or not isinstance(project_meta, dict):
                    continue
                payload_rel = project_meta.get("payload")
                if isinstance(payload_rel, str):
                    _strip_build_residue(_fs.relative_member(staged, payload_rel, label="project payload"))

            _copy_published_apps(
                staged, selected_apps, source_commit=resolved_commit,
                source_tree=source_tree, deadline=effective_deadline,
            )
            marketplace_receipt = _marketplace.export_marketplace(
                repository,
                source_commit=resolved_commit,
                source_tree=source_tree,
                composition_tree=composition_tree,
                staged=staged,
                deadline=effective_deadline,
            )
            if (expected_marketplace_plugins is not None) != (marketplace_receipt is not None):
                raise LocalPromotionError(
                    "Promoted composition_tree marketplace presence disagrees with source commit"
                )

            applications: dict[str, dict[str, str]] = {}
            built_projects = built_record.get("projects", {})
            for app in selected_apps:
                component = sources[app].component
                project_key = _project_key_for_component(component)
                if project_key not in built_projects:
                    raise LocalPromotionError(
                        f"Built install-source.json is missing project {project_key!r} for app {app!r}"
                    )
                applications[app] = {
                    "component": component, "project_key": project_key,
                    "app_dir": f"apps/{app}", "wheels_dir": f"{_WHEELS_DIR}/{component}",
                }

            manifest: dict[str, Any] = {
                "schema": _MANIFEST_SCHEMA, "version": _MANIFEST_VERSION, "kind": _LOCAL_KIND,
                "source_commit": resolved_commit, "source_tree": source_tree,
                "main_seed": resolved_main_seed, "composition_tree": composition_tree,
                "promoted_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "source_policy": source_policy, "apps": list(selected_apps),
                "components": list(closure_components),
                "wheels_dir": _WHEELS_DIR, "install_source": _INSTALL_SOURCE_NAME,
                "source_dir": _SOURCE_DIR, "applications": applications,
                **({"min_age_days": min_age_days} if min_age_days is not None else {}),
                **({"marketplace_dir": _MARKETPLACE_DIR} if marketplace_receipt is not None else {}),
            }
            (staged / _MANIFEST_NAME).write_text(
                json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8",
            )
            validator = _promoted_footprint()
            validator.validate_promoted_directory(staged, deadline=effective_deadline)
            _verify_generation_contents(
                staged, selected_apps=selected_apps, expected_project_keys=expected_project_keys,
                source_commit=resolved_commit, source_tree=source_tree, deadline=effective_deadline,
            )
            _marketplace.verify_marketplace(
                staged,
                source_commit=resolved_commit,
                source_tree=source_tree,
                composition_tree=composition_tree,
                expected_plugins=expected_marketplace_plugins,
                deadline=effective_deadline,
            )

            # Only touch target after staging is fully built and verified; hold exclusive rw lease
            # continuously across mirroring, selector flip, and any rollback/cleanup on failure.
            saved_backup: Path | None = None
            with _fs.hold_footprint_lease(target, exclusive=True, deadline=effective_deadline):
                try:
                    created_target = not os.path.lexists(target)
                    if created_target:
                        preparation._private_output_directory(target)
                    owner_marker = target / _OWNER_MARKER_NAME
                    if not os.path.lexists(target / _MANIFEST_NAME):
                        created_owner_marker = not os.path.lexists(owner_marker)
                        _fs.write_owner_marker(target)

                    mirror_txn = _publish_fp.begin_constant_target_mirror(
                        target, staged, has_marketplace=marketplace_receipt is not None,
                        deadline=effective_deadline, retained_out=retained_paths, verify_prior_marketplace=True,
                    )
                    validator.validate_local_manifest(manifest)
                    temp_manifest = _fs.write_selector_temp(target, manifest)
                    temp_stat = temp_manifest.lstat()
                    temp_manifest_identity = (temp_stat.st_dev, temp_stat.st_ino)
                    _replace_selector(temp_manifest, target / _MANIFEST_NAME)
                    temp_manifest = None
                    published = True
                    owner_marker.unlink(missing_ok=True)
                    saved_backup = mirror_txn.commit(save_backup=True)
                    mirror_txn = None
                    validator.validate_promoted_directory(target, deadline=effective_deadline)
                finally:
                    if temp_manifest is not None:
                        temp_manifest.unlink(missing_ok=True)
                    if not published:
                        definitely_unpublished = _selector_confirms_unpublished(
                            target, temp_manifest_identity,
                        )
                        if not definitely_unpublished:
                            # Selector commit succeeded before interruption; finalize marker cleanup cleanly.
                            (target / _OWNER_MARKER_NAME).unlink(missing_ok=True)
                            if mirror_txn is not None:
                                try:
                                    mirror_txn.commit(save_backup=True)
                                except Exception:  # noqa: BLE001
                                    (target / _fs.IN_PROGRESS_MARKER_NAME).unlink(missing_ok=True)
                        elif mirror_txn is not None:
                            try:
                                mirror_txn.rollback()
                            except Exception:  # noqa: BLE001
                                pass
                            if not mirror_txn.rolled_back:
                                retained_paths.extend(mirror_txn.retained_paths)
                        if (
                            definitely_unpublished
                            and created_owner_marker
                            and os.path.lexists(target / _OWNER_MARKER_NAME)
                        ):
                            (target / _OWNER_MARKER_NAME).unlink(missing_ok=True)
                        if (
                            definitely_unpublished
                            and created_target
                            and not os.path.lexists(target / _MANIFEST_NAME)
                            and os.path.lexists(target)
                        ):
                            shutil.rmtree(target, ignore_errors=True)

            _fs.prune_inactive_entries(
                target, active_generation=None, retain_retired_seconds=retain_retired_seconds,
                protected_generations=normalized_protected,
                deadline=min(effective_deadline, time.monotonic() + 30.0),
            )
            effective_protected = (
                (*protect_backups, saved_backup) if saved_backup is not None else protect_backups
            )
            _fs.prune_backups(
                target,
                retain_count=retain_backups,
                retain_retired_seconds=retain_retired_seconds,
                protect=effective_protected,
            )
            _prune.prune_sibling_staging_and_temps(
                target, active_staging=staged.name, retain_retired_seconds=retain_retired_seconds,
            )
            result: dict[str, Any] = {
                "action": "promoted",
                "output": str(target),
                "manifest": manifest,
            }
            if saved_backup is not None:
                result["previous_backup"] = str(saved_backup)
            return result
        except BaseException as error:
            failure = error
            raise
        finally:
            if temp_manifest is not None:
                temp_manifest.unlink(missing_ok=True)
            retained_in_staged = any(
                os.path.lexists(p) and p.resolve().is_relative_to(staged.resolve())
                for p in retained_paths
            )
            if not retained_in_staged:
                _discard_staging(staged, error=failure)
            elif failure is None or not source_preparation_process._cleanup_unconfirmed(failure):
                _prune.release_staging_cleanup_guard(staged)


def restore_local(
    output: Path,
    backup_dir: Path,
    *,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Transactionally restore constant-target ``output`` from a verified rollback backup."""
    effective_deadline = time.monotonic() + 300.0 if deadline is None else deadline
    return _publish_fp.restore_constant_target(
        output,
        backup_dir,
        validator=_promoted_footprint(),
        verify_contents=_verify_generation_contents,
        project_key_for_component=_project_key_for_component,
        replace_selector=_replace_selector,
        selector_confirms_unpublished=_selector_confirms_unpublished,
        deadline=effective_deadline,
    )


def _find_cleanup_errors(error: BaseException) -> list[BaseException]:
    """Collect OwnedCleanupError instances (or retryable cleanup owners) in ``error``'s chain."""
    owned_error_type = procutil_module("owned_process").OwnedCleanupError
    found: list[BaseException] = []
    seen: set[int] = set()
    pending: list[BaseException | None] = [error]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, owned_error_type) or callable(getattr(current, "retry_cleanup", None)):
            found.append(current)
        pending.extend((current.__cause__, current.__context__))
    return found


def _settle_cleanup_errors(
    errors: list[BaseException], *, cleanup_seconds: float = _NATIVE_CLEANUP_SECONDS,
) -> list[BaseException]:
    """Retry each cleanup owner under its own finite budget; return any still unsettled."""
    still_unsettled: list[BaseException] = []
    settled_staging: list[Path] = []
    unsettled_staging: set[Path] = set()
    for item in errors:
        retained = getattr(item, "_retained_staging_path", None)
        retry = getattr(item, "retry_cleanup", None)
        if not callable(retry):
            still_unsettled.append(item)
            if isinstance(retained, Path):
                unsettled_staging.add(retained)
            continue
        try:
            retry(deadline=time.monotonic() + cleanup_seconds)
        except Exception:
            still_unsettled.append(item)
            if isinstance(retained, Path):
                unsettled_staging.add(retained)
        else:
            if isinstance(retained, Path):
                settled_staging.append(retained)
    for retained in dict.fromkeys(settled_staging):
        if retained not in unsettled_staging:
            _discard_staging(retained, error=None)
    return still_unsettled


prune_local = _prune.prune_local


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--source-checkout", type=Path)
    parser.add_argument("--restore", type=Path, help="Restore --output from a prior constant-target backup")
    parser.add_argument("--prune-only", action="store_true", help="Prune excess backups, retired generations, and orphaned staging dirs")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--commit", default="HEAD", help="Git commit or ref to promote (default: HEAD)")
    parser.add_argument("--main-seed", help="Main commit/ref for version seeding (default: origin/main or main)")
    parser.add_argument("--app", action="append", dest="apps", default=[], metavar="NAME", help="Application to promote (repeatable)")
    parser.add_argument("--source-policy", choices=("governed", "seasoned-public"), default="governed")
    parser.add_argument("--min-age-days", type=int, help="Minimum release age for seasoned-public")
    parser.add_argument("--uv", type=Path, help="Explicit path to uv executable")
    parser.add_argument("--timeout", type=float, default=1800.0, help="Wall-time budget in seconds (default: 1800)")
    parser.add_argument("--retain-retired-seconds", type=float, default=None, help="Grace window before pruning retired generations or excess backups")
    parser.add_argument("--retain-backups", type=int, default=None, help="Recent unprotected backups to keep (default: 2 for promote; for --prune-only, 0 if --protect-backup else 1)")
    parser.add_argument("--protect-backup", action="append", dest="protect_backups", type=Path, default=[], metavar="PATH", help="Rollback backup directory to exempt from pruning (repeatable)")
    parser.add_argument("--protect-generation", action="append", dest="protected_generations", default=[], metavar="GEN", help="Retired legacy generation ID or generations/<id> to retain (repeatable)")
    parser.add_argument("--force", action="store_true", help="Rebuild even when --output already matches")
    args = parser.parse_args(argv)
    if int(bool(args.source_checkout)) + int(bool(args.restore)) + int(bool(args.prune_only)) != 1:
        parser.error("Provide exactly one of --source-checkout, --restore, or --prune-only")
    if not math.isfinite(args.timeout) or not 0 < args.timeout <= 7200:
        parser.error("--timeout must be finite seconds in (0, 7200]")
    if args.retain_retired_seconds is not None and (not math.isfinite(args.retain_retired_seconds) or args.retain_retired_seconds < 0):
        parser.error("--retain-retired-seconds must be a finite non-negative number")
    if args.retain_backups is not None and args.retain_backups < 0:
        parser.error("--retain-backups must be a non-negative integer")
    if args.source_policy == "governed" and args.min_age_days is not None:
        parser.error("--min-age-days requires --source-policy seasoned-public")

    deadline = time.monotonic() + args.timeout
    try:
        with redirect_stdout(sys.stderr):
            if args.prune_only:
                retain_b = args.retain_backups if args.retain_backups is not None else (0 if args.protect_backups else 1)
                retain_s = 0.0 if args.retain_retired_seconds is None else args.retain_retired_seconds
                result = prune_local(
                    args.output,
                    protected_generations=tuple(args.protected_generations) if args.protected_generations else None,
                    protect_backups=tuple(args.protect_backups),
                    retain_backups=retain_b, retain_retired_seconds=retain_s, deadline=deadline,
                )
            elif args.restore is not None:
                result = restore_local(args.output, args.restore, deadline=deadline)
            else:
                assert args.source_checkout is not None
                retain_s = _DEFAULT_RETAIN_SECONDS if args.retain_retired_seconds is None else args.retain_retired_seconds
                result = promote_local(
                    args.source_checkout, args.output, commit=args.commit, main_seed=args.main_seed,
                    apps=tuple(args.apps) if args.apps else None, source_policy=args.source_policy,
                    min_age_days=args.min_age_days, uv=args.uv, deadline=deadline, force=args.force,
                    retain_retired_seconds=retain_s, protect_backups=tuple(args.protect_backups),
                    protected_generations=tuple(args.protected_generations) if args.protected_generations else None,
                    retain_backups=2 if args.retain_backups is None else args.retain_backups,
                )
    except Exception as error:
        cleanup_errors = _find_cleanup_errors(error)
        if cleanup_errors:
            unsettled = _settle_cleanup_errors(cleanup_errors)
            if unsettled:
                _RETAINED_CLEANUP.extend(unsettled)
                for item in unsettled:
                    diagnostics = getattr(item, "diagnostics", None)
                    public_fields = getattr(diagnostics, "public_fields", None)
                    if callable(public_fields):
                        print(
                            f"local_promoted_footprint: unsettled native cleanup diagnostics: "
                            f"{json.dumps(public_fields(), sort_keys=True)}",
                            file=sys.stderr,
                        )
                raise
        print(f"local_promoted_footprint: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
