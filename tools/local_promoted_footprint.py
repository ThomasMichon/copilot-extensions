#!/usr/bin/env python3
"""Atomically produce a validated local promoted-footprint folder from a Git commit.

Composes strictly from committed Git objects through the canonical version-preserving
promotion and wheel-building owners without mutating tracked source version files or
publishing Git refs/tags.
"""
from __future__ import annotations

import argparse
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stdout
from datetime import datetime, timezone
import errno
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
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
_VERSIONED_RUNTIME_DIR = _REPO_ROOT / "libs" / "versioned-runtime"
for _path_entry in (str(_TOOLS_DIR), str(_VERSIONED_RUNTIME_DIR)):
    if _path_entry not in sys.path:
        sys.path.insert(0, _path_entry)

import application_roster
import local_install_source
import prepare_runtime_source as preparation
import published_application
from source_preparation_process import procutil_module
from standalone_python_artifacts import COMPONENTS
import versioned_runtime_publication as runtime_publication

_SHA40 = re.compile(r"[0-9a-f]{40}")
_SHA256_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_APP_NAME_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_MANIFEST_NAME = "promoted-footprint.json"
_MANIFEST_SCHEMA = "copilot-extensions.promoted-footprint"
_MANIFEST_VERSION = 1
_LOCAL_KIND = "local-promotion"
_INSTALL_SOURCE_NAME = "install-source.json"
_WHEELS_DIR = "wheels"
_SOURCE_DIR = "source"
_GENERATIONS_DIR = "generations"
_DEFAULT_RETAIN_SECONDS = 3600.0
_WIN_LOCK_OFFSET = 1 << 30


class LocalPromotionError(RuntimeError):
    """Raised when local promoted-footprint production refuses inputs or fails validation."""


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


def _ordinary(path: Path) -> None:
    if ".." in path.parts:
        raise LocalPromotionError(f"Promoted-footprint path must not contain parent components: {path}")
    for candidate in reversed((path, *path.parents)):
        try:
            metadata = candidate.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(metadata.st_mode) or getattr(metadata, "st_file_attributes", 0) & 0x400:
            raise LocalPromotionError(f"Promoted-footprint path must not traverse links: {candidate}")


def _ordinary_tree(root: Path, *, deadline: float) -> None:
    def _on_error(error: OSError) -> None:
        raise error

    for directory, children, files in os.walk(root, followlinks=False, onerror=_on_error):
        preparation._remaining(deadline)
        for entry in (Path(directory), *(Path(directory) / name for name in (*children, *files))):
            info = entry.lstat()
            if (
                stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & 0x400
                or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
            ):
                raise LocalPromotionError(
                    f"Promoted-footprint tree contains a linked or non-ordinary entry: {entry}"
                )


def _sha256_file(path: Path, *, deadline: float) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1 << 20):
            preparation._remaining(deadline)
            digest.update(chunk)
    return f"sha256:{digest.hexdigest()}"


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


def _lock_windows_fd(fd: int, *, msvcrt_mod: Any, deadline: float) -> None:
    """Lock 1 byte past EOF on Windows without writing to the lockfile."""
    while True:
        preparation._remaining(deadline)
        os.lseek(fd, _WIN_LOCK_OFFSET, os.SEEK_SET)
        try:
            msvcrt_mod.locking(fd, msvcrt_mod.LK_NBLCK, 1)
            return
        except OSError as error:
            if (
                not isinstance(error, PermissionError)
                and error.errno not in {errno.EACCES, errno.EDEADLK, errno.EAGAIN}
            ):
                raise
            time.sleep(min(0.1, preparation._remaining(deadline)))


def _unlock_windows_fd(fd: int, *, msvcrt_mod: Any) -> None:
    os.lseek(fd, _WIN_LOCK_OFFSET, os.SEEK_SET)
    msvcrt_mod.locking(fd, msvcrt_mod.LK_UNLCK, 1)


@contextmanager
def _promotion_lock(lock_path: Path, *, deadline: float) -> Iterator[None]:
    _ordinary(lock_path)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    acquired = False
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise LocalPromotionError(f"Promotion lockfile is not a regular file: {lock_path}")
        if sys.platform == "win32":
            import msvcrt

            _lock_windows_fd(fd, msvcrt_mod=msvcrt, deadline=deadline)
            acquired = True
        else:
            import fcntl

            while True:
                preparation._remaining(deadline)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except OSError as error:
                    if error.errno not in {errno.EACCES, errno.EAGAIN}:
                        raise
                    time.sleep(min(0.1, preparation._remaining(deadline)))
        yield
    finally:
        if acquired:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    _unlock_windows_fd(fd, msvcrt_mod=msvcrt)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def _relative_member(root: Path, relative: Any, *, label: str) -> Path:
    if (
        not isinstance(relative, str)
        or not relative
        or relative != relative.strip()
        or relative.startswith(("/", "\\"))
        or "\\" in relative
        or ":" in relative
    ):
        raise LocalPromotionError(f"{label} must be a footprint-relative POSIX path: {relative!r}")
    parts = PurePosixPath(relative).parts
    if not parts or any(part in {".", ".."} for part in parts):
        raise LocalPromotionError(f"{label} must not traverse parents: {relative!r}")
    member = root / relative
    _ordinary(member)
    if not member.resolve().is_relative_to(root.resolve()):
        raise LocalPromotionError(f"{label} resolves outside promoted footprint: {relative!r}")
    return member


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
    _ordinary(directory)
    if not directory.is_dir():
        raise LocalPromotionError(f"Promoted payload directory is missing: {directory}")
    _ordinary_tree(directory, deadline=deadline)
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
            wheel_path = _relative_member(
                root, f"{wheels_rel}/{row['filename']}", label=f"wheel {row['filename']}",
            )
            if not wheel_path.is_file():
                raise LocalPromotionError(f"Missing promoted wheel: {wheel_path}")
            actual = _sha256_file(wheel_path, deadline=deadline)
            if actual != row["sha256"]:
                raise LocalPromotionError(
                    f"Promoted wheel digest mismatch for {row['filename']}: {actual} != {row['sha256']}"
                )


def _verify_generation_contents(
    gen_root: Path,
    *,
    selected_apps: tuple[str, ...],
    source_commit: str,
    source_tree: str,
    deadline: float,
) -> dict[str, Any]:
    """Verify source/, every declared project payload, copied apps/<app>/, and all wheels."""
    preparation._remaining(deadline)
    for forbidden in (gen_root / ".changefiles", gen_root / _SOURCE_DIR / ".changefiles"):
        if os.path.lexists(forbidden):
            raise LocalPromotionError(
                f"Promoted footprint unexpectedly contains .changefiles: {forbidden}"
            )
    source_dir = gen_root / _SOURCE_DIR
    _ordinary(source_dir)
    if not source_dir.is_dir():
        raise LocalPromotionError(f"Promoted footprint is missing source directory: {source_dir}")
    install_source_path = gen_root / _INSTALL_SOURCE_NAME
    _ordinary(install_source_path)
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
    for key, project in projects.items():
        if key == "composition:core":
            continue
        payload_dir = _relative_member(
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


def _assert_safe_replace_target(output: Path) -> None:
    """Refuse to overwrite a non-empty directory that is not a local-promotion footprint."""
    if not os.path.lexists(output):
        return
    _ordinary(output)
    info = output.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise LocalPromotionError(f"--output exists and is not a directory: {output}")
    entries = list(output.iterdir())
    if not entries:
        return
    manifest_path = output / _MANIFEST_NAME
    if not os.path.lexists(manifest_path):
        raise LocalPromotionError(
            f"--output {output} is a non-empty directory without {_MANIFEST_NAME}; "
            "refusing to replace an unrelated directory"
        )
    _ordinary(manifest_path)
    if not manifest_path.is_file():
        raise LocalPromotionError(f"--output {_MANIFEST_NAME} is not a regular file: {manifest_path}")
    try:
        parsed = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise LocalPromotionError(
            f"--output {output} contains an unreadable {_MANIFEST_NAME}; refusing to replace: {error}"
        ) from error
    if (
        not isinstance(parsed, dict)
        or parsed.get("schema") != _MANIFEST_SCHEMA
        or parsed.get("kind") != _LOCAL_KIND
    ):
        raise LocalPromotionError(
            f"--output {output} is not a {_LOCAL_KIND} promoted footprint; refusing to replace"
        )


def _existing_matches(
    output: Path, *, source_commit: str, source_tree: str, main_seed: str,
    selected_apps: tuple[str, ...], source_policy: str, min_age_days: int | None,
    deadline: float,
) -> dict[str, Any] | None:
    if not os.path.lexists(output):
        return None
    validator = _promoted_footprint()
    try:
        validated = validator.validate_promoted_directory(output, deadline=deadline)
    except validator.PromotedFootprintError:
        preparation._remaining(deadline)
        return None
    except OSError:
        preparation._remaining(deadline)
        return None
    if validated.get("kind") != _LOCAL_KIND:
        return None
    manifest = validated.get("manifest")
    if not isinstance(manifest, dict):
        return None
    gen_dir = manifest.get("generation_dir")
    if not isinstance(gen_dir, str) or not gen_dir:
        return None
    if (
        manifest.get("source_commit") != source_commit
        or manifest.get("source_tree") != source_tree
        or manifest.get("main_seed") != main_seed
        or manifest.get("apps") != list(selected_apps)
        or manifest.get("source_policy") != source_policy
        or manifest.get("min_age_days") != min_age_days
        or manifest.get("install_source") != f"{gen_dir}/{_INSTALL_SOURCE_NAME}"
        or manifest.get("wheels_dir") != f"{gen_dir}/{_WHEELS_DIR}"
        or manifest.get("source_dir") != f"{gen_dir}/{_SOURCE_DIR}"
    ):
        return None
    try:
        gen_root = _relative_member(output, gen_dir, label="generation_dir")
        validator.validate_promoted_directory(gen_root, deadline=deadline)
        _verify_generation_contents(
            gen_root,
            selected_apps=selected_apps,
            source_commit=source_commit,
            source_tree=source_tree,
            deadline=deadline,
        )
    except (OSError, ValueError, LocalPromotionError, validator.PromotedFootprintError):
        preparation._remaining(deadline)
        return None
    return manifest


def _rename_directory(source: Path, destination: Path, *, deadline: float | None) -> None:
    preparation._rename_prepared(source, destination, deadline=deadline)


def _replace_selector(source: Path, destination: Path) -> None:
    runtime_publication.replace_selector(source, destination)


def _retired_timestamp(marker: Path, *, now: float) -> float:
    if marker.is_file() and not marker.is_symlink():
        try:
            value = float(marker.read_text(encoding="utf-8").strip())
            if math.isfinite(value):
                return value
        except (OSError, ValueError):
            pass
    try:
        marker.write_text(f"{now:.6f}\n", encoding="utf-8")
    except OSError:
        pass
    return now


def _remove_entry(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        try:
            path.unlink()
        except OSError:
            pass


def _prune_inactive_entries(
    output: Path, *, active_generation: str,
    retain_retired_seconds: float = _DEFAULT_RETAIN_SECONDS, now: float | None = None,
) -> None:
    """Retain retired generations for a reader grace window; prune only expired ones."""
    current_time = time.time() if now is None else now
    generations_root = output / _GENERATIONS_DIR
    if generations_root.is_dir() and not generations_root.is_symlink():
        entries = list(generations_root.iterdir())
        live_names = {entry.name for entry in entries if not entry.name.startswith(".")}
        for entry in entries:
            if entry.name == active_generation:
                continue
            if entry.name.startswith("."):
                if entry.name.endswith(".retired") and entry.name != ".legacy-flat.retired":
                    if entry.name[1:-len(".retired")] not in live_names:
                        entry.unlink(missing_ok=True)
                continue
            marker = generations_root / f".{entry.name}.retired"
            if current_time - _retired_timestamp(marker, now=current_time) < retain_retired_seconds:
                continue
            _remove_entry(entry)
            if not os.path.lexists(entry):
                marker.unlink(missing_ok=True)
    legacy_paths = [
        output / name for name in ("apps", _WHEELS_DIR, _SOURCE_DIR, _INSTALL_SOURCE_NAME)
        if os.path.lexists(output / name)
    ]
    legacy_marker = generations_root / ".legacy-flat.retired"
    if legacy_paths:
        if current_time - _retired_timestamp(legacy_marker, now=current_time) >= retain_retired_seconds:
            for legacy in legacy_paths:
                _remove_entry(legacy)
            if not any(os.path.lexists(p) for p in legacy_paths):
                legacy_marker.unlink(missing_ok=True)
    elif os.path.lexists(legacy_marker):
        legacy_marker.unlink(missing_ok=True)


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


def _project_key_for_component(component: str) -> str:
    if component == "worktree-manager":
        return "worktree-manager"
    if component in COMPONENTS:
        return f"standalone:{component}"
    return component


def _write_selector_temp(output: Path, manifest: dict[str, Any]) -> Path:
    temp_path = output / f".{_MANIFEST_NAME}.{uuid.uuid4().hex[:12]}.tmp"
    encoded = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(temp_path, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    return temp_path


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
) -> dict[str, Any]:
    """Promote ``commit`` from ``source_checkout`` into a validated local footprint folder."""
    effective_deadline = time.monotonic() + 1800.0 if deadline is None else deadline
    preparation._remaining(effective_deadline)
    if (
        isinstance(retain_retired_seconds, bool)
        or not isinstance(retain_retired_seconds, (int, float))
        or not math.isfinite(retain_retired_seconds)
        or retain_retired_seconds < 0
    ):
        raise LocalPromotionError("retain_retired_seconds must be a finite non-negative number")
    if source_policy not in {"governed", "seasoned-public"}:
        raise LocalPromotionError(f"Unsupported source_policy: {source_policy!r}")
    if source_policy == "governed" and min_age_days is not None:
        raise LocalPromotionError("--min-age-days requires --source-policy seasoned-public")
    if min_age_days is not None and (type(min_age_days) is not int or min_age_days < 0):
        raise LocalPromotionError("--min-age-days must be a non-negative integer")

    repository = _resolve_checkout(source_checkout, deadline=effective_deadline)
    target = output.absolute()
    _ordinary(target)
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

    lock_path = target.parent / f".{target.name}.promote.lock"
    with _promotion_lock(lock_path, deadline=effective_deadline):
        _assert_safe_replace_target(target)
        if not force:
            existing = _existing_matches(
                target,
                source_commit=resolved_commit,
                source_tree=source_tree,
                main_seed=resolved_main_seed,
                selected_apps=selected_apps,
                source_policy=source_policy,
                min_age_days=min_age_days,
                deadline=effective_deadline,
            )
            if existing is not None:
                return {
                    "action": "unchanged",
                    "output": str(target),
                    "manifest": existing,
                }

        resolved_uv = str(uv) if uv is not None else shutil.which("uv")
        if not resolved_uv:
            raise LocalPromotionError("Local promoted-footprint build requires uv on PATH or --uv")

        projects = tuple(
            f"standalone:{component}" if component in COMPONENTS else component
            for component in closure_components
        )
        created_target = not os.path.lexists(target)
        if created_target:
            preparation._private_output_directory(target)
        generations_root = target / _GENERATIONS_DIR
        _ordinary(generations_root)
        created_generations = not os.path.lexists(generations_root)
        if created_generations:
            generations_root.mkdir(mode=0o700)
        elif not generations_root.is_dir():
            raise LocalPromotionError(f"Generations path is not a directory: {generations_root}")
        # Sweep any abandoned staging dirs from earlier interrupted runs under the producer lock.
        for leftover in list(generations_root.iterdir()):
            if leftover.name.startswith(".staging-"):
                shutil.rmtree(leftover, ignore_errors=True)

        gen_id = f"{resolved_commit[:12]}-{uuid.uuid4().hex[:12]}"
        generation_rel = f"{_GENERATIONS_DIR}/{gen_id}"
        staged = generations_root / f".staging-{uuid.uuid4().hex[:12]}"
        generation_path = generations_root / gen_id
        temp_manifest: Path | None = None
        published = False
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

            _copy_published_apps(
                staged, selected_apps, source_commit=resolved_commit,
                source_tree=source_tree, deadline=effective_deadline,
            )

            gen_applications: dict[str, dict[str, str]] = {}
            root_applications: dict[str, dict[str, str]] = {}
            built_projects = built_record.get("projects", {})
            for app in selected_apps:
                component = sources[app].component
                project_key = _project_key_for_component(component)
                if project_key not in built_projects:
                    raise LocalPromotionError(
                        f"Built install-source.json is missing project {project_key!r} for app {app!r}"
                    )
                gen_applications[app] = {
                    "component": component, "project_key": project_key,
                    "app_dir": f"apps/{app}", "wheels_dir": f"{_WHEELS_DIR}/{component}",
                }
                root_applications[app] = {
                    "component": component, "project_key": project_key,
                    "app_dir": f"{generation_rel}/apps/{app}",
                    "wheels_dir": f"{generation_rel}/{_WHEELS_DIR}/{component}",
                }

            common_fields: dict[str, Any] = {
                "schema": _MANIFEST_SCHEMA, "version": _MANIFEST_VERSION, "kind": _LOCAL_KIND,
                "source_commit": resolved_commit, "source_tree": source_tree,
                "main_seed": resolved_main_seed, "composition_tree": composition_tree,
                "promoted_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "source_policy": source_policy, "apps": list(selected_apps),
                "components": list(closure_components),
            }
            if min_age_days is not None:
                common_fields["min_age_days"] = min_age_days

            gen_manifest: dict[str, Any] = {
                **common_fields, "wheels_dir": _WHEELS_DIR, "install_source": _INSTALL_SOURCE_NAME,
                "source_dir": _SOURCE_DIR, "applications": gen_applications,
            }
            (staged / _MANIFEST_NAME).write_text(
                json.dumps(gen_manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8",
            )
            validator = _promoted_footprint()
            validator.validate_promoted_directory(staged, deadline=effective_deadline)
            _verify_generation_contents(
                staged, selected_apps=selected_apps, source_commit=resolved_commit,
                source_tree=source_tree, deadline=effective_deadline,
            )

            _rename_directory(staged, generation_path, deadline=effective_deadline)

            root_manifest: dict[str, Any] = {
                **common_fields, "generation_dir": generation_rel,
                "wheels_dir": f"{generation_rel}/{_WHEELS_DIR}",
                "install_source": f"{generation_rel}/{_INSTALL_SOURCE_NAME}",
                "source_dir": f"{generation_rel}/{_SOURCE_DIR}",
                "applications": root_applications,
            }
            validator.validate_local_manifest(root_manifest)
            temp_manifest = _write_selector_temp(target, root_manifest)
            _replace_selector(temp_manifest, target / _MANIFEST_NAME)
            temp_manifest = None
            published = True

            validator.validate_promoted_directory(target, deadline=effective_deadline)
            _prune_inactive_entries(
                target, active_generation=gen_id, retain_retired_seconds=retain_retired_seconds,
            )
            return {"action": "promoted", "output": str(target), "manifest": root_manifest}
        finally:
            if temp_manifest is not None:
                temp_manifest.unlink(missing_ok=True)
            if os.path.lexists(staged):
                shutil.rmtree(staged, ignore_errors=True)
            if not published and os.path.lexists(generation_path):
                shutil.rmtree(generation_path, ignore_errors=True)
            if not published and created_generations and os.path.lexists(generations_root):
                try:
                    generations_root.rmdir()
                except OSError:
                    pass
            if not published and created_target and os.path.lexists(target):
                shutil.rmtree(target, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--source-checkout", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--commit", default="HEAD", help="Git commit or ref to promote (default: HEAD)")
    parser.add_argument("--main-seed", help="Main commit/ref for version seeding (default: origin/main or main)")
    parser.add_argument(
        "--app", action="append", dest="apps", default=[], metavar="NAME",
        help="Application to promote (repeatable; default: all declared roster apps at --commit)",
    )
    parser.add_argument("--source-policy", choices=("governed", "seasoned-public"), default="governed")
    parser.add_argument("--min-age-days", type=int, help="Minimum release age for seasoned-public")
    parser.add_argument("--uv", type=Path, help="Explicit path to uv executable")
    parser.add_argument("--timeout", type=float, default=1800.0, help="Wall-time budget in seconds (default: 1800)")
    parser.add_argument("--force", action="store_true", help="Rebuild even when --output already matches")
    args = parser.parse_args(argv)
    if not math.isfinite(args.timeout) or not 0 < args.timeout <= 7200:
        parser.error("--timeout must be finite seconds in (0, 7200]")
    if args.source_policy == "governed" and args.min_age_days is not None:
        parser.error("--min-age-days requires --source-policy seasoned-public")

    deadline = time.monotonic() + args.timeout
    try:
        with redirect_stdout(sys.stderr):
            result = promote_local(
                args.source_checkout, args.output, commit=args.commit, main_seed=args.main_seed,
                apps=tuple(args.apps) if args.apps else None, source_policy=args.source_policy,
                min_age_days=args.min_age_days, uv=args.uv, deadline=deadline, force=args.force,
            )
    except Exception as error:
        print(f"local_promoted_footprint: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
