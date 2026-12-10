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
import ctypes
from datetime import datetime, timezone
import errno
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
import time
from typing import Any, Protocol, cast
import uuid

_TOOLS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TOOLS_DIR.parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import application_roster
import local_install_source
import prepare_runtime_source as preparation
from source_preparation_process import procutil_module
from standalone_python_artifacts import COMPONENTS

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
_AT_FDCWD = -100
_RENAME_EXCHANGE = 2


class LocalPromotionError(RuntimeError):
    """Raised when local promoted-footprint production refuses inputs or fails validation."""


class _PromotedFootprintModule(Protocol):
    PromotedFootprintError: type[Exception]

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

            if info.st_size == 0:
                os.write(fd, b"\0")
            while True:
                preparation._remaining(deadline)
                os.lseek(fd, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    acquired = True
                    break
                except OSError as error:
                    if error.errno not in {errno.EACCES, errno.EDEADLK, errno.EAGAIN}:
                        raise
                    time.sleep(min(0.1, preparation._remaining(deadline)))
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

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def _verify_install_source_wheels(
    root: Path, install_source: dict[str, Any], *, deadline: float,
) -> None:
    projects = install_source.get("projects")
    if not isinstance(projects, dict) or not projects:
        raise LocalPromotionError("install-source.json has no built projects")
    resolved_root = root.resolve()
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
            wheel_path = root / wheels_rel / row["filename"]
            _ordinary(wheel_path)
            if (
                not wheel_path.is_file()
                or not wheel_path.resolve().is_relative_to(resolved_root)
            ):
                raise LocalPromotionError(f"Missing promoted wheel: {wheel_path}")
            actual = _sha256_file(wheel_path, deadline=deadline)
            if actual != row["sha256"]:
                raise LocalPromotionError(
                    f"Promoted wheel digest mismatch for {row['filename']}: {actual} != {row['sha256']}"
                )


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
    if (
        manifest.get("source_commit") != source_commit
        or manifest.get("source_tree") != source_tree
        or manifest.get("main_seed") != main_seed
        or manifest.get("apps") != list(selected_apps)
        or manifest.get("source_policy") != source_policy
        or manifest.get("min_age_days") != min_age_days
        or manifest.get("install_source") != _INSTALL_SOURCE_NAME
        or manifest.get("wheels_dir") != _WHEELS_DIR
    ):
        return None
    install_source_path = output / _INSTALL_SOURCE_NAME
    try:
        _ordinary(install_source_path)
        if not install_source_path.is_file():
            return None
        install_source = json.loads(install_source_path.read_text(encoding="utf-8"))
        if (
            not isinstance(install_source, dict)
            or install_source.get("source_commit") != source_commit
            or install_source.get("source_tree") != source_tree
        ):
            return None
        _verify_install_source_wheels(output, install_source, deadline=deadline)
        for app in selected_apps:
            runtime_source = output / "apps" / app / "runtime-source.json"
            _ordinary(runtime_source)
            if not runtime_source.is_file():
                return None
            binding = json.loads(runtime_source.read_text(encoding="utf-8"))
            if (
                not isinstance(binding, dict)
                or binding.get("source_commit") != source_commit
                or binding.get("source_tree") != source_tree
            ):
                return None
    except (OSError, ValueError, LocalPromotionError):
        return None
    return manifest


def _try_linux_exchange(staged: Path, output: Path) -> bool:
    if sys.platform != "linux":
        return False
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        renameat2 = getattr(libc, "renameat2", None)
        if renameat2 is None:
            return False
        renameat2.argtypes = [
            ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint,
        ]
        renameat2.restype = ctypes.c_int
        rc = int(renameat2(
            _AT_FDCWD, os.fsencode(staged), _AT_FDCWD, os.fsencode(output), _RENAME_EXCHANGE,
        ))
        return rc == 0
    except OSError:
        return False


def _rename_directory(source: Path, destination: Path, *, deadline: float | None) -> None:
    preparation._rename_prepared(source, destination, deadline=deadline)


def _publish_staged_directory(staged: Path, output: Path, *, deadline: float) -> None:
    if not os.path.lexists(output):
        _rename_directory(staged, output, deadline=deadline)
        return
    if _try_linux_exchange(staged, output):
        # ``staged`` now holds the previous footprint; remove it best-effort.
        shutil.rmtree(staged, ignore_errors=True)
        return
    backup = output.parent / f".{output.name}.previous-{uuid.uuid4().hex[:12]}"
    _rename_directory(output, backup, deadline=deadline)
    try:
        _rename_directory(staged, output, deadline=deadline)
    except BaseException:
        try:
            if not os.path.lexists(output) and os.path.lexists(backup):
                _rename_directory(backup, output, deadline=None)
        except OSError:
            pass
        raise
    shutil.rmtree(backup, ignore_errors=True)


def _copy_published_apps(
    staged: Path, selected_apps: tuple[str, ...], *,
    source_commit: str, source_tree: str, deadline: float,
) -> None:
    apps_root = staged / "apps"
    apps_root.mkdir(mode=0o700)
    for app in selected_apps:
        preparation._remaining(deadline)
        emitted = staged / _SOURCE_DIR / "apps" / app
        _ordinary(emitted)
        if not emitted.is_dir():
            raise LocalPromotionError(
                f"Composed promoted tree is missing published application directory: apps/{app}"
            )
        _ordinary_tree(emitted, deadline=deadline)
        runtime_source = emitted / "runtime-source.json"
        if not runtime_source.is_file():
            raise LocalPromotionError(
                f"Published application apps/{app} is missing runtime-source.json"
            )
        binding = json.loads(runtime_source.read_text(encoding="utf-8"))
        if (
            not isinstance(binding, dict)
            or binding.get("source_commit") != source_commit
            or binding.get("source_tree") != source_tree
        ):
            raise LocalPromotionError(
                f"Published application apps/{app} runtime-source.json does not bind to "
                f"{source_commit[:12]}"
            )
        shutil.copytree(emitted, apps_root / app, symlinks=False)


def _project_key_for_component(component: str) -> str:
    if component == "worktree-manager":
        return "worktree-manager"
    if component in COMPONENTS:
        return f"standalone:{component}"
    return component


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
) -> dict[str, Any]:
    """Promote ``commit`` from ``source_checkout`` into a validated local footprint folder."""
    effective_deadline = time.monotonic() + 1800.0 if deadline is None else deadline
    preparation._remaining(effective_deadline)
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
        staged = target.parent / f".{target.name}.staging-{uuid.uuid4().hex[:12]}"
        try:
            record = local_install_source.compose(
                repository,
                resolved_commit,
                resolved_main_seed,
                staged,
                finalized_main=False,
                deadline=effective_deadline,
                projects=projects,
                published_applications=True,
            )
            composition = record.get("composition")
            composition_tree = (
                composition.get("tree") if isinstance(composition, dict) else None
            )
            if not isinstance(composition_tree, str) or _SHA40.fullmatch(composition_tree) is None:
                raise LocalPromotionError("Composition did not record a valid composition_tree")

            built_record = local_install_source.build_projects(
                staged,
                record,
                projects=projects,
                source_policy=source_policy,
                min_age_days=min_age_days,
                uv=resolved_uv,
                deadline=effective_deadline,
            )
            build_tools = staged / "build-tools"
            if os.path.lexists(build_tools):
                shutil.rmtree(build_tools)

            for forbidden in (staged / ".changefiles", staged / _SOURCE_DIR / ".changefiles"):
                if os.path.lexists(forbidden):
                    raise LocalPromotionError(
                        f"Promoted footprint unexpectedly contains .changefiles: {forbidden}"
                    )

            _copy_published_apps(
                staged,
                selected_apps,
                source_commit=resolved_commit,
                source_tree=source_tree,
                deadline=effective_deadline,
            )
            _verify_install_source_wheels(staged, built_record, deadline=effective_deadline)

            applications_meta: dict[str, dict[str, str]] = {}
            built_projects = built_record.get("projects", {})
            for app in selected_apps:
                component = sources[app].component
                project_key = _project_key_for_component(component)
                if project_key not in built_projects:
                    raise LocalPromotionError(
                        f"Built install-source.json is missing project {project_key!r} for app {app!r}"
                    )
                applications_meta[app] = {
                    "component": component,
                    "project_key": project_key,
                    "app_dir": f"apps/{app}",
                    "wheels_dir": f"{_WHEELS_DIR}/{component}",
                }

            manifest: dict[str, Any] = {
                "schema": _MANIFEST_SCHEMA,
                "version": _MANIFEST_VERSION,
                "kind": _LOCAL_KIND,
                "source_commit": resolved_commit,
                "source_tree": source_tree,
                "main_seed": resolved_main_seed,
                "composition_tree": composition_tree,
                "promoted_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "source_policy": source_policy,
                "apps": list(selected_apps),
                "components": list(closure_components),
                "wheels_dir": _WHEELS_DIR,
                "install_source": _INSTALL_SOURCE_NAME,
                "source_dir": _SOURCE_DIR,
                "applications": applications_meta,
            }
            if min_age_days is not None:
                manifest["min_age_days"] = min_age_days

            (staged / _MANIFEST_NAME).write_text(
                json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8",
            )
            validator = _promoted_footprint()
            validator.validate_promoted_directory(staged, deadline=effective_deadline)

            _publish_staged_directory(staged, target, deadline=effective_deadline)
            return {
                "action": "promoted",
                "output": str(target),
                "manifest": manifest,
            }
        finally:
            if os.path.lexists(staged):
                shutil.rmtree(staged, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--source-checkout", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--commit", default="HEAD", help="Git commit or ref to promote (default: HEAD)")
    parser.add_argument(
        "--main-seed",
        help="Main commit/ref for version-preserving seeding (default: origin/main or main)",
    )
    parser.add_argument(
        "--app", action="append", dest="apps", default=[], metavar="NAME",
        help="Application to promote (repeatable; default: all declared roster apps at --commit)",
    )
    parser.add_argument(
        "--source-policy", choices=("governed", "seasoned-public"), default="governed",
        help="Build toolchain source policy (default: governed)",
    )
    parser.add_argument(
        "--min-age-days", type=int,
        help="Minimum release age for --source-policy seasoned-public",
    )
    parser.add_argument("--uv", type=Path, help="Explicit path to uv executable")
    parser.add_argument(
        "--timeout", type=float, default=1800.0,
        help="Finite wall-time budget in seconds (default: 1800)",
    )
    parser.add_argument(
        "--force", action="store_true",
        help="Rebuild and replace --output even when it already matches the selected commit",
    )
    args = parser.parse_args(argv)
    if not math.isfinite(args.timeout) or not 0 < args.timeout <= 7200:
        parser.error("--timeout must be finite seconds in (0, 7200]")
    if args.source_policy == "governed" and args.min_age_days is not None:
        parser.error("--min-age-days requires --source-policy seasoned-public")

    deadline = time.monotonic() + args.timeout
    try:
        with redirect_stdout(sys.stderr):
            result = promote_local(
                args.source_checkout,
                args.output,
                commit=args.commit,
                main_seed=args.main_seed,
                apps=tuple(args.apps) if args.apps else None,
                source_policy=args.source_policy,
                min_age_days=args.min_age_days,
                uv=args.uv,
                deadline=deadline,
                force=args.force,
            )
    except Exception as error:
        print(f"local_promoted_footprint: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
