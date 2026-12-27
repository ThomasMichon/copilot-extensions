"""Content-bound wheel and toolchain reuse for local application preparation.

Never grants release approval or skips content/profile/toolchain validation:
- Private shared toolchain directories are used only when the containing root
  and its ancestors pass native owner-private checks; shared/world-writable
  parents fall back to isolated per-run toolchains and never scan siblings.
- Intra-run deduplication keys each wheel on its pre-build working-tree content
  hash, declared build resources, locked toolchain ID, and timestamp normalization.
- Cross-run wheel reuse scans only completed private sibling outputs
  (containing a valid ``applications.json``), retains each candidate wheel by
  exact SHA-256, and re-validates every archive member and metadata field
  against the current admitted source tree through ``validate_wheel`` before
  copying bytes from the held file descriptor. Any mismatch or error falls back
  to a fresh build.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import time
from typing import Any, TYPE_CHECKING, cast

if TYPE_CHECKING:
    from build_toolchain_lock import ToolchainLock

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover
    import tomli as tomllib

TOOLCHAIN_CACHE_DIR = ".toolchain-cache"
_MAX_COMPLETED_SIBLINGS = 8
_MAX_SCANDIR_ENTRIES = 4096
_MAX_CANDIDATES_PER_KEY = 4
_ACTIVE_REUSE_ROOTS: ContextVar[tuple[Path, ...]] = ContextVar("_ACTIVE_REUSE_ROOTS", default=())


def active_reuse_roots() -> tuple[Path, ...]:
    """Return the active private reuse roots scoped by ``prepare_applications``."""
    return _ACTIVE_REUSE_ROOTS.get()


@contextmanager
def reuse_roots_scope(roots: tuple[Path, ...]) -> Iterator[None]:
    """Scope private wheel/toolchain reuse roots to one ``prepare_applications`` build."""
    token = _ACTIVE_REUSE_ROOTS.set(roots)
    try:
        yield
    finally:
        _ACTIVE_REUSE_ROOTS.reset(token)


@dataclass
class WheelCacheStats:
    intra_run_hits: int = 0
    cross_run_hits: int = 0
    fresh_builds: int = 0


def _normalize_dist_name(name: str) -> str:
    return re.sub(r"[-_.]+", "_", name).lower()


def _is_ordinary_nonlink(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return not path.is_symlink() and not bool(getattr(info, "st_file_attributes", 0) & 0x400)


def resolve_private_cache_root(search_root: Path) -> Path | None:
    """Return *search_root* only when it and its ancestors pass native owner-private checks."""
    import source_preparation_process as preparation_process

    try:
        candidate = search_root.resolve(strict=True)
        if not candidate.is_dir() or not _is_ordinary_nonlink(candidate):
            return None
        permissions = preparation_process.procutil_module("python_cache_permissions")
        permissions.check(candidate, private=True)
        permissions.check_ancestors(candidate)
    except (ImportError, OSError, PermissionError, ValueError):
        return None
    return candidate


def resolve_shared_toolchain_dir(search_root: Path, *, create: bool = True) -> Path | None:
    """Return an owner-private shared ``build-tools`` slot under *search_root*, or ``None``."""
    import source_preparation_process as preparation_process

    private_root = resolve_private_cache_root(search_root)
    if private_root is None:
        return None
    cache_dir = private_root / TOOLCHAIN_CACHE_DIR
    try:
        permissions = preparation_process.procutil_module("python_cache_permissions")
        owner = preparation_process.procutil_module("_daemon_instance_owner")
        if os.path.lexists(cache_dir):
            if not _is_ordinary_nonlink(cache_dir) or not cache_dir.is_dir():
                return None
            permissions.check(cache_dir, private=True)
        elif not create:
            return None
        else:
            owner.mkdir_private(cache_dir, exist_ok=True)
            if not _is_ordinary_nonlink(cache_dir):
                return None
            permissions.check(cache_dir, private=True)
    except (ImportError, OSError, PermissionError, ValueError):
        return None
    return cache_dir / "build-tools"


def _verify_single_toolchain_slot(
    slot: Path, permissions: Any, *, seconds: float,
) -> bool:
    if not _is_ordinary_nonlink(slot) or not slot.is_dir():
        return False
    permissions.check(slot, private=True)
    permissions.check_bytecode(slot, max_entries=100_000, seconds=seconds)
    return True


def verify_existing_toolchain_dir(
    toolchain_dir: Path, *, deadline: float | None = None,
) -> bool:
    """Verify a toolchain slot, its parent, and any ``.<name>.alt-*`` siblings are private and bytecode-clean."""
    import prepare_runtime_source as preparation
    import source_preparation_process as preparation_process

    try:
        parent = toolchain_dir.parent
        alt_prefix = f".{toolchain_dir.name}.alt-"
        alt_slots: list[Path] = []
        if os.path.lexists(parent):
            if not _is_ordinary_nonlink(parent) or not parent.is_dir():
                return False
            with os.scandir(parent) as entries:
                for entry in entries:
                    if entry.name.startswith(alt_prefix):
                        alt_slots.append(Path(entry.path))
        has_primary = os.path.lexists(toolchain_dir)
        if not has_primary and not alt_slots:
            return True
        permissions = preparation_process.procutil_module("python_cache_permissions")
        permissions.check(parent, private=True)
        seconds = preparation._remaining(deadline) if deadline is not None else 60.0
        if has_primary and not _verify_single_toolchain_slot(toolchain_dir, permissions, seconds=seconds):
            return False
        for alt in alt_slots:
            if not _verify_single_toolchain_slot(alt, permissions, seconds=seconds):
                return False
    except (ImportError, OSError, PermissionError, ValueError):
        return False
    return True


def find_reusable_toolchain_dir(
    previous: Path, *, search_root: Path | None = None, deadline: float | None = None,
) -> Path | None:
    """Locate a verified private toolchain dir for *previous* (per-attempt or shared cache)."""
    from install_source import _member

    candidates: list[Path] = []
    try:
        per_attempt = _member(previous, "inputs/build-tools")
        if per_attempt.is_dir():
            candidates.append(per_attempt)
    except (OSError, ValueError):
        pass
    if search_root is not None:
        shared = resolve_shared_toolchain_dir(search_root, create=False)
        if shared is not None and (
            shared.is_dir()
            or any(
                entry.name.startswith(f".{shared.name}.alt-")
                for entry in os.scandir(shared.parent)
            )
        ):
            candidates.append(shared)
    for candidate in candidates:
        if verify_existing_toolchain_dir(candidate, deadline=deadline):
            return candidate
    return None


def resolve_toolchain_with_fallback(
    default_dir: Path,
    shared_dir: Path | None,
    *,
    resolver: Callable[[Path], ToolchainLock],
    deadline: float | None = None,
) -> ToolchainLock:
    """Resolve a shared private toolchain, falling back to *default_dir* if damaged."""
    import prepare_runtime_source as preparation
    from build_toolchain_lock import ArtifactBuildError

    if shared_dir is not None and verify_existing_toolchain_dir(shared_dir, deadline=deadline):
        try:
            return resolver(shared_dir)
        except ArtifactBuildError:
            if deadline is not None:
                preparation._remaining(deadline)
    return resolver(default_dir)


def _declared_explicit_inputs(directory: Path) -> set[Path]:
    """Return resolved declared metadata, package-data, and data-file paths inside *directory*."""
    pyproject_path = directory / "pyproject.toml"
    if not _is_ordinary_nonlink(pyproject_path) or not pyproject_path.is_file():
        return set()
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    project = data.get("project")
    raw_paths: list[str] = []
    if isinstance(project, dict):
        readme = project.get("readme")
        if isinstance(readme, str):
            raw_paths.append(readme)
        elif isinstance(readme, dict) and isinstance(readme.get("file"), str):
            raw_paths.append(readme["file"])
        lic = project.get("license")
        if isinstance(lic, dict) and isinstance(lic.get("file"), str):
            raw_paths.append(lic["file"])
        license_files = project.get("license-files")
        if isinstance(license_files, list):
            for item in license_files:
                if not isinstance(item, str):
                    continue
                if any(ch in item for ch in ("*", "?", "[")):
                    for matched in directory.glob(item):
                        if matched.is_file():
                            raw_paths.append(matched.relative_to(directory).as_posix())
                else:
                    raw_paths.append(item)
    tool = data.get("tool")
    setuptools_cfg = tool.get("setuptools") if isinstance(tool, dict) else None
    if isinstance(setuptools_cfg, dict):
        packages_cfg = setuptools_cfg.get("packages")
        find_cfg = packages_cfg.get("find") if isinstance(packages_cfg, dict) else None
        where_raw = find_cfg.get("where") if isinstance(find_cfg, dict) else None
        bases = [directory / w for w in where_raw if isinstance(w, str)] if isinstance(where_raw, list) else [directory / "src", directory]
        package_data = setuptools_cfg.get("package-data")
        if isinstance(package_data, dict):
            for pkg_name, patterns in package_data.items():
                if not isinstance(pkg_name, str) or not isinstance(patterns, list):
                    continue
                for base in bases:
                    if not base.is_dir():
                        continue
                    pkg_roots = (
                        [p for p in base.iterdir() if p.is_dir()]
                        if pkg_name == "*"
                        else [base.joinpath(*pkg_name.split("."))]
                    )
                    for pkg_root in pkg_roots:
                        if not pkg_root.is_dir():
                            continue
                        for pattern in patterns:
                            if not isinstance(pattern, str):
                                continue
                            if "\\" in pattern or pattern.startswith("/") or ".." in pattern.split("/"):
                                raise ValueError(f"declared package-data pattern escapes project root: {pattern!r}")
                            for matched in pkg_root.glob(pattern):
                                if matched.is_file():
                                    raw_paths.append(matched.relative_to(directory).as_posix())
        data_files = setuptools_cfg.get("data-files")
        if isinstance(data_files, dict):
            for entries in data_files.values():
                if isinstance(entries, list):
                    for item in entries:
                        if isinstance(item, str):
                            raw_paths.append(item)
    root_resolved = directory.resolve()
    declared: set[Path] = set()
    for rel in raw_paths:
        if not rel or Path(rel).is_absolute() or ".." in Path(rel).parts:
            raise ValueError(f"declared build input escapes project root: {rel!r}")
        candidate = (directory / rel).resolve()
        if not candidate.is_relative_to(root_resolved):
            raise ValueError(f"declared build input escapes project root: {rel!r}")
        if not _is_ordinary_nonlink(directory / rel) or not candidate.is_file():
            raise ValueError(f"declared build input is missing or linked: {rel!r}")
        declared.add(candidate)
    return declared


_TOP_LEVEL_BUILD_DIRS = frozenset({"build", "dist"})


def _build_tree_hash(directory: Path) -> str:
    """Hash every build-input file's relative path, mode, and bytes, excluding only deployment sidecars."""
    from build_python_artifacts import _PAYLOAD_IGNORE_DIR_NAMES, _PAYLOAD_IGNORE_SUFFIXES
    from build_toolchain_lock import _hash_fields
    from versioned_runtime_source import SOURCE_FILE

    if not _is_ordinary_nonlink(directory) or not directory.is_dir():
        raise ValueError(f"build input directory is not an ordinary directory: {directory}")
    declared_inputs = _declared_explicit_inputs(directory)
    sidecars = frozenset({SOURCE_FILE, "snapshot-provenance.json"})
    nested_ignored = _PAYLOAD_IGNORE_DIR_NAMES - _TOP_LEVEL_BUILD_DIRS
    entries: dict[str, tuple[str, str]] = {}
    for path in sorted(directory.rglob("*")):
        rel_parts = path.relative_to(directory).parts
        resolved_path = path.resolve()
        is_declared = resolved_path in declared_inputs
        if not is_declared:
            if ".test-runs" in rel_parts:
                continue
            if len(rel_parts) >= 2 and rel_parts[0] in _TOP_LEVEL_BUILD_DIRS:
                continue
            if any(part in nested_ignored for part in rel_parts[:-1]):
                continue
            if any(part.endswith(".egg-info") for part in rel_parts):
                continue
        if not _is_ordinary_nonlink(path):
            raise ValueError(f"build input contains a symlink or reparse point: {path}")
        if not path.is_file():
            continue
        if not is_declared and len(rel_parts) == 1 and rel_parts[0] in sidecars:
            continue
        if not is_declared and path.suffix in _PAYLOAD_IGNORE_SUFFIXES:
            continue
        mode_str = f"{stat.S_IMODE(path.lstat().st_mode):04o}"
        entries[path.relative_to(directory).as_posix()] = (mode_str, hashlib.sha256(path.read_bytes()).hexdigest())
    for extra_path in sorted(declared_inputs):
        rel = extra_path.relative_to(directory.resolve()).as_posix()
        if rel not in entries:
            mode_str = f"{stat.S_IMODE(extra_path.lstat().st_mode):04o}"
            entries[rel] = (mode_str, hashlib.sha256(extra_path.read_bytes()).hexdigest())
    flattened = [field for rel in sorted(entries) for field in (rel, entries[rel][0], entries[rel][1])]
    return _hash_fields(*flattened)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return f"sha256:{digest.hexdigest()}"


def _copy_verified_wheel(
    source_path: Path, expected_sha256: str, out_dir: Path, *,
    reserved_names: set[str] | None,
) -> Path | None:
    """Copy a previously built intra-run wheel after verifying its digest and filename uniqueness."""
    if not _is_ordinary_nonlink(source_path) or not source_path.is_file():
        return None
    if _sha256_file(source_path) != expected_sha256:
        return None
    filename = source_path.name
    if reserved_names is not None and filename in reserved_names:
        from build_toolchain_lock import ArtifactBuildError

        raise ArtifactBuildError(
            f"cached wheel produced {filename!r}, which another source already "
            "produced earlier in this same invocation -- a real filename collision, not a retry"
        )
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / filename
    if source_path.resolve() != dest.resolve():
        shutil.copyfile(source_path, dest)
    if _sha256_file(dest) != expected_sha256:
        dest.unlink(missing_ok=True)
        return None
    if reserved_names is not None:
        reserved_names.add(filename)
    return dest


@dataclass(frozen=True)
class _SiblingWheelCandidate:
    row: dict[str, Any]
    wheel_path: Path
    sha256: str
    inputs_dir: Path
    source_rel: str
    artifact: dict[str, Any]
    manifest_doc: dict[str, Any]


class WheelBuildCache:
    """Content-addressed intra-run and cross-run verified wheel cache for one ``ToolchainLock``."""

    def __init__(
        self,
        *,
        toolchain: ToolchainLock,
        candidate_root: Path,
        adopter: bool,
        search_roots: tuple[Path, ...],
        deadline: float | None,
        directory_hash: Callable[[Path], str],
    ) -> None:
        self._toolchain = toolchain
        self._toolchain_record = toolchain.record
        self._toolchain_lock_id = toolchain.lock_id
        self._toolchain_generator = toolchain.generator
        self._candidate_root = candidate_root.resolve()
        self._adopter = adopter
        self._search_roots = search_roots
        self._deadline = deadline
        self._raw_directory_hash = directory_hash
        self._dir_hashes: dict[Path, str] = {}
        self._build_hashes: dict[Path, str] = {}
        self._intra_run: dict[tuple[str, tuple[str, ...], str, bool], tuple[Path, str]] = {}
        self._sibling_index: dict[tuple[str, str], list[_SiblingWheelCandidate]] | None = None
        self._verified_artifacts: dict[tuple[Path, str], bool] = {}
        self._compatible_tags: frozenset[Any] | None = None
        self.stats = WheelCacheStats()

    def directory_hash(self, directory: Path) -> str:
        resolved = directory.resolve()
        cached = self._dir_hashes.get(resolved)
        if cached is not None:
            return cached
        value = self._raw_directory_hash(directory)
        self._dir_hashes[resolved] = value
        return value

    def build_tree_hash(self, directory: Path) -> str:
        resolved = directory.resolve()
        cached = self._build_hashes.get(resolved)
        if cached is not None:
            return cached
        value = _build_tree_hash(directory)
        self._build_hashes[resolved] = value
        return value

    def _standalone_component(self, source_dir: Path) -> str | None:
        if self._adopter:
            return None
        from standalone_python_artifacts import COMPONENTS

        try:
            relative = source_dir.resolve().relative_to(self._candidate_root).as_posix()
        except ValueError:
            return None
        return next((name for name, path in COMPONENTS.items() if path == relative), None)

    def _resource_hashes(
        self, source_dir: Path, component: str | None, *, candidate_root: Path | None = None,
        hash_fn: Callable[[Path], str] | None = None,
    ) -> tuple[str, ...]:
        root = self._candidate_root if candidate_root is None else candidate_root.resolve()
        compute = self.directory_hash if hash_fn is None else hash_fn
        if component is not None:
            from standalone_consumers import standalone_build_resources
            from standalone_python_artifacts import COMPONENTS, embedded_projects

            roots = list(standalone_build_resources(COMPONENTS[component], source_root=root))
            if component == "worktree-manager":
                roots.extend(directory for directory, _data in embedded_projects(source_dir).values())
            return tuple(
                f"{path.resolve().relative_to(root).as_posix()}:{compute(path)}"
                for path in sorted({p.resolve() for p in roots}, key=str)
                if path.is_dir()
            )
        if (source_dir / "setup.py").is_file() and not self._adopter:
            from plugin_runtime_resources import build_resource_roots

            roots = list(build_resource_roots(source_dir, root=root))
            return tuple(
                f"{path.resolve().relative_to(root).as_posix()}:{compute(path)}"
                for path in sorted({p.resolve() for p in roots}, key=str)
                if path.is_dir()
            )
        return ()

    def _ensure_sibling_index(self) -> dict[tuple[str, str], list[_SiblingWheelCandidate]]:
        if self._sibling_index is not None:
            return self._sibling_index
        index: dict[tuple[str, str], list[_SiblingWheelCandidate]] = {}
        self._sibling_index = index
        if not self._search_roots:
            return index

        try:
            import prepare_runtime_source as preparation
            import source_preparation_process as preparation_process
            from install_source import MANIFEST, _member, _read
            from promotion_python_artifacts import validate_manifest
            permissions = preparation_process.procutil_module("python_cache_permissions")
        except ImportError:
            return index

        completed: list[tuple[int, Path]] = []
        seen_roots: set[Path] = set()
        for raw_root in self._search_roots:
            private_root = resolve_private_cache_root(raw_root)
            if private_root is None or private_root in seen_roots:
                continue
            seen_roots.add(private_root)
            try:
                with os.scandir(private_root) as entries:
                    for entry_index, entry in enumerate(entries):
                        if self._deadline is not None:
                            preparation._remaining(self._deadline)
                        if entry_index >= _MAX_SCANDIR_ENTRIES:
                            break
                        if entry.name == TOOLCHAIN_CACHE_DIR or not entry.is_dir(follow_symlinks=False):
                            continue
                        sibling = Path(entry.path)
                        if not _is_ordinary_nonlink(sibling):
                            continue
                        try:
                            permissions.check(sibling, private=True)
                            completion = _read(_member(sibling, "applications.json"))
                            if (
                                completion.get("schema") != "copilot-extensions.prepared-applications"
                                or type(completion.get("version")) is not int
                                or completion["version"] != 1
                                or not isinstance(completion.get("snapshots"), dict)
                                or not completion["snapshots"]
                            ):
                                continue
                            completed.append((entry.stat(follow_symlinks=False).st_mtime_ns, sibling))
                        except (OSError, PermissionError, ValueError):
                            continue
            except OSError:
                continue

        seen_digests: dict[tuple[str, str], set[str]] = {}
        for _mtime, sibling in sorted(completed, reverse=True)[:_MAX_COMPLETED_SIBLINGS]:
            if self._deadline is not None:
                preparation._remaining(self._deadline)
            try:
                inputs_dir = _member(sibling, "inputs")
                manifest_doc = _read(_member(inputs_dir, MANIFEST))
            except (OSError, ValueError):
                continue
            projects = manifest_doc.get("projects")
            if not isinstance(projects, dict):
                continue
            for project in projects.values():
                if not isinstance(project, dict):
                    continue
                artifact = project.get("artifact")
                wheels_rel = project.get("wheels")
                if not isinstance(artifact, dict) or not isinstance(wheels_rel, str):
                    continue
                if artifact.get("build_toolchain") != self._toolchain_record:
                    continue
                try:
                    validate_manifest(artifact)
                except Exception:  # noqa: BLE001 - corrupt/foreign sibling manifest is simply skipped
                    continue
                for row in artifact.get("wheels", ()):
                    if not isinstance(row, dict):
                        continue
                    filename = row.get("filename")
                    sha256 = row.get("sha256")
                    dist_name = row.get("name")
                    source_rel = row.get("source")
                    if (
                        not isinstance(filename, str)
                        or not isinstance(sha256, str)
                        or not isinstance(dist_name, str)
                        or not isinstance(source_rel, str)
                        or row.get("generator") != self._toolchain_generator
                    ):
                        continue
                    try:
                        wheel_path = _member(inputs_dir, wheels_rel + "/" + filename)
                    except (OSError, ValueError):
                        continue
                    if not _is_ordinary_nonlink(wheel_path) or not wheel_path.is_file():
                        continue
                    from artifact_source_build import parse_wheel_identity

                    try:
                        parsed = parse_wheel_identity(wheel_path, error_type=ValueError, numeric_version=True)
                    except ValueError:
                        continue
                    key = (_normalize_dist_name(parsed["name"]), parsed["version"])
                    bucket_digests = seen_digests.setdefault(key, set())
                    if sha256 in bucket_digests or len(bucket_digests) >= _MAX_CANDIDATES_PER_KEY:
                        continue
                    bucket_digests.add(sha256)
                    index.setdefault(key, []).append(
                        _SiblingWheelCandidate(
                            row=row, wheel_path=wheel_path, sha256=sha256,
                            inputs_dir=inputs_dir, source_rel=source_rel,
                            artifact=artifact, manifest_doc=manifest_doc,
                        )
                    )
        return index

    def _try_cross_run_reuse(
        self,
        source_dir: Path,
        out_dir: Path,
        *,
        component: str | None,
        reserved_names: set[str] | None,
    ) -> tuple[Path, str] | None:
        index = self._ensure_sibling_index()
        if not index:
            return None
        try:
            pyproject = tomllib.loads((source_dir / "pyproject.toml").read_text(encoding="utf-8"))
            project_tbl = pyproject["project"]
            dist_key = _normalize_dist_name(str(project_tbl["name"]))
            wheel_version = str(project_tbl["version"]).replace("-", ".")
        except (OSError, UnicodeDecodeError, KeyError, TypeError, ValueError):
            return None
        candidates = index.get((dist_key, wheel_version))
        if not candidates:
            return None

        import prepare_runtime_source as preparation
        from build_toolchain_lock import ArtifactBuildError, _assert_toolchain_satisfies_build_requires
        from install_source import _member
        from installer_wheel_snapshot import retain_wheel_inputs
        try:
            from local_install_adopter import declared_sources
            from packaging.tags import parse_tag, sys_tags
            from promotion_python_artifacts import PromotionArtifactError, validate_source_binding, validate_wheel
        except ImportError:
            return None

        try:
            current_tree_hash = self.build_tree_hash(source_dir)
            current_resource_hashes = self._resource_hashes(
                source_dir, component, candidate_root=self._candidate_root, hash_fn=self.build_tree_hash,
            )
        except (OSError, ValueError, RuntimeError):
            return None

        if self._compatible_tags is None:
            self._compatible_tags = frozenset(sys_tags())

        for candidate in candidates:
            if self._deadline is not None:
                preparation._remaining(self._deadline)
            row = candidate.row
            filename = str(row["filename"])
            if reserved_names is not None and filename in reserved_names:
                raise ArtifactBuildError(
                    f"cached wheel produced {filename!r}, which another source already "
                    "produced earlier in this same invocation -- a real filename collision, not a retry"
                )
            try:
                sibling_source_root = _member(candidate.inputs_dir, "source")
                artifact_key = (candidate.inputs_dir, str(candidate.artifact.get("artifact_id", "")))
                binding_ok = self._verified_artifacts.get(artifact_key)
                if binding_ok is None:
                    try:
                        with declared_sources(candidate.manifest_doc):
                            validate_source_binding(candidate.artifact, sibling_source_root)
                        binding_ok = True
                    except (OSError, ValueError, KeyError, TypeError, RuntimeError, PromotionArtifactError, ArtifactBuildError):
                        binding_ok = False
                    self._verified_artifacts[artifact_key] = binding_ok
                if not binding_ok:
                    continue
                sibling_source_dir = _member(sibling_source_root, candidate.source_rel)
                if _build_tree_hash(sibling_source_dir) != current_tree_hash:
                    continue
                sibling_resource_hashes = self._resource_hashes(
                    sibling_source_dir, component, candidate_root=sibling_source_root, hash_fn=_build_tree_hash,
                )
                if sibling_resource_hashes != current_resource_hashes:
                    continue
                tag_str = "-".join(str(row[field]) for field in ("python_tag", "abi_tag", "platform_tag"))
                if not self._compatible_tags.intersection(parse_tag(tag_str)):
                    continue
                with retain_wheel_inputs(
                    {filename: candidate.wheel_path},
                    {filename: candidate.sha256},
                    max_wheels=1,
                    max_archive_bytes=128 << 20,
                    max_total_bytes=128 << 20,
                    max_snapshot_bytes=128 << 20,
                    deadline=self._deadline if self._deadline is not None else time.monotonic() + 600.0,
                ) as retained:
                    archive = retained.archives[filename]
                    validate_wheel(
                        archive,
                        row,
                        source_dir=source_dir,
                        component=component,
                        candidate_root=self._candidate_root,
                    )
                    _assert_toolchain_satisfies_build_requires(
                        source_dir, self._toolchain, deadline=self._deadline,
                    )
                    out_dir.mkdir(parents=True, exist_ok=True)
                    dest = out_dir / filename
                    archive.seek(0)
                    with dest.open("wb") as target_stream:
                        shutil.copyfileobj(archive, target_stream, 1 << 20)
                    retained.verify()
                if _sha256_file(dest) != candidate.sha256:
                    dest.unlink(missing_ok=True)
                    continue
                if reserved_names is not None:
                    reserved_names.add(filename)
                return dest, candidate.sha256
            except TimeoutError:
                raise
            except (
                OSError, ValueError, KeyError, TypeError, RuntimeError,
                ImportError, PromotionArtifactError, ArtifactBuildError,
            ):
                continue
        return None

    def try_reuse_or_build(
        self,
        source_dir: Path,
        out_dir: Path,
        *,
        build_fn: Callable[[], Path],
        reserved_names: set[str] | None,
        normalize_timestamps: bool,
    ) -> Path:
        """Return a content-verified cached wheel or invoke *build_fn* on cache miss."""
        component = self._standalone_component(source_dir)
        try:
            source_hash = self.build_tree_hash(source_dir)
            resource_hashes = self._resource_hashes(source_dir, component, hash_fn=self.build_tree_hash)
        except (OSError, ValueError, RuntimeError):
            built = build_fn()
            self.stats.fresh_builds += 1
            return built
        cache_key = (source_hash, resource_hashes, self._toolchain_lock_id, normalize_timestamps)

        existing = self._intra_run.get(cache_key)
        if existing is not None:
            cached_path, cached_sha = existing
            copied = _copy_verified_wheel(
                cached_path, cached_sha, out_dir, reserved_names=reserved_names,
            )
            if copied is not None:
                self.stats.intra_run_hits += 1
                return copied
            self._intra_run.pop(cache_key, None)

        if normalize_timestamps:
            reused = self._try_cross_run_reuse(
                source_dir, out_dir, component=component, reserved_names=reserved_names,
            )
            if reused is not None:
                dest, sha256 = reused
                self._intra_run[cache_key] = (dest, sha256)
                self.stats.cross_run_hits += 1
                return dest

        built = build_fn()
        self.stats.fresh_builds += 1
        try:
            self._intra_run[cache_key] = (built, _sha256_file(built))
        except OSError:
            pass
        return built


def install_builder_wheel_cache(
    builder: Any,
    *,
    toolchain: ToolchainLock,
    candidate_root: Path,
    adopter: bool,
    search_roots: tuple[Path, ...],
    deadline: float | None,
) -> WheelBuildCache | None:
    """Wrap *builder*'s ``build_wheel`` and ``directory_content_hash`` for one run."""
    raw_build_wheel = getattr(builder, "build_wheel", None)
    raw_dir_hash = getattr(builder, "directory_content_hash", None)
    if (
        not callable(raw_build_wheel)
        or not callable(raw_dir_hash)
        or not hasattr(toolchain, "lock_id")
        or not hasattr(toolchain, "generator")
        or not hasattr(toolchain, "record")
    ):
        return None
    cache = WheelBuildCache(
        toolchain=toolchain,
        candidate_root=candidate_root,
        adopter=adopter,
        search_roots=search_roots,
        deadline=deadline,
        directory_hash=cast(Callable[[Path], str], raw_dir_hash),
    )

    def cached_build_wheel(
        source_dir: Path,
        out_dir: Path,
        *args: Any,
        toolchain: Any = None,
        reserved_names: set[str] | None = None,
        offline: bool = False,
        normalize_timestamps: bool = False,
        **kwargs: Any,
    ) -> Path:
        if (
            offline
            or toolchain is not cache._toolchain
            or not isinstance(source_dir, Path)
            or not isinstance(out_dir, Path)
            or not (source_dir / "pyproject.toml").is_file()
        ):
            return cast(
                Path,
                raw_build_wheel(
                    source_dir, out_dir, *args,
                    toolchain=toolchain, reserved_names=reserved_names,
                    offline=offline, normalize_timestamps=normalize_timestamps,
                    **kwargs,
                ),
            )
        return cache.try_reuse_or_build(
            source_dir,
            out_dir,
            build_fn=lambda: cast(
                Path,
                raw_build_wheel(
                    source_dir, out_dir, *args,
                    toolchain=toolchain, reserved_names=reserved_names,
                    offline=offline, normalize_timestamps=normalize_timestamps,
                    **kwargs,
                ),
            ),
            reserved_names=reserved_names,
            normalize_timestamps=normalize_timestamps,
        )

    builder.build_wheel = cached_build_wheel
    builder.directory_content_hash = cache.directory_hash
    return cache
