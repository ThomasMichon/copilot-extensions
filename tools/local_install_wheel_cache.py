"""Content-bound wheel and toolchain reuse for local application preparation."""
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
    import source_preparation_process as proc

    try:
        cand = search_root.resolve(strict=True)
        if not cand.is_dir() or not _is_ordinary_nonlink(cand):
            return None
        perms = proc.procutil_module("python_cache_permissions")
        perms.check(cand, private=True)
        perms.check_ancestors(cand)
        return cand
    except (ImportError, OSError, PermissionError, ValueError):
        return None


def resolve_shared_toolchain_dir(search_root: Path, *, create: bool = True) -> Path | None:
    import source_preparation_process as proc

    pr = resolve_private_cache_root(search_root)
    if pr is None:
        return None
    cd = pr / TOOLCHAIN_CACHE_DIR
    try:
        perms, owner = proc.procutil_module("python_cache_permissions"), proc.procutil_module("_daemon_instance_owner")
        if not os.path.lexists(cd):
            if not create:
                return None
            owner.mkdir_private(cd, exist_ok=True)
        if not _is_ordinary_nonlink(cd) or not cd.is_dir():
            return None
        perms.check(cd, private=True)
        return cd / "build-tools"
    except (ImportError, OSError, PermissionError, ValueError):
        return None


def _verify_single_toolchain_slot(slot: Path, perms: Any, *, seconds: float) -> bool:
    if not _is_ordinary_nonlink(slot) or not slot.is_dir():
        return False
    perms.check(slot, private=True)
    perms.check_bytecode(slot, max_entries=100_000, seconds=seconds)
    return True


def verify_existing_toolchain_dir(toolchain_dir: Path, *, deadline: float | None = None) -> bool:
    import prepare_runtime_source as preparation
    import source_preparation_process as proc

    try:
        parent, pref = toolchain_dir.parent, f".{toolchain_dir.name}.alt-"
        alts: list[Path] = []
        if os.path.lexists(parent):
            if not _is_ordinary_nonlink(parent) or not parent.is_dir():
                return False
            with os.scandir(parent) as entries:
                alts = [Path(e.path) for e in entries if e.name.startswith(pref)]
        has_p = os.path.lexists(toolchain_dir)
        if not has_p and not alts:
            return True
        perms = proc.procutil_module("python_cache_permissions")
        perms.check(parent, private=True)
        sec = preparation._remaining(deadline) if deadline is not None else 60.0
        return all(_verify_single_toolchain_slot(s, perms, seconds=sec) for s in ([toolchain_dir] if has_p else []) + alts)
    except (ImportError, OSError, PermissionError, ValueError):
        return False


def find_reusable_toolchain_dir(
    previous: Path, *, search_root: Path | None = None, deadline: float | None = None,
) -> Path | None:
    from install_source import _member

    cands: list[Path] = []
    try:
        pa = _member(previous, "inputs/build-tools")
        if pa.is_dir():
            cands.append(pa)
    except (OSError, ValueError):
        pass
    if search_root is not None:
        sh = resolve_shared_toolchain_dir(search_root, create=False)
        if sh is not None and (sh.is_dir() or any(e.name.startswith(f".{sh.name}.alt-") for e in os.scandir(sh.parent))):
            cands.append(sh)
    return next((c for c in cands if verify_existing_toolchain_dir(c, deadline=deadline)), None)


def resolve_toolchain_with_fallback(
    default_dir: Path, shared_dir: Path | None, *, resolver: Callable[[Path], ToolchainLock], deadline: float | None = None,
) -> ToolchainLock:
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
    pyproject_path = directory / "pyproject.toml"
    if not _is_ordinary_nonlink(pyproject_path) or not pyproject_path.is_file():
        return set()
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    project = data.get("project")
    raw_paths: list[str] = []
    if isinstance(project, dict):
        readme, lic = project.get("readme"), project.get("license")
        if isinstance(readme, str):
            raw_paths.append(readme)
        elif isinstance(readme, dict) and isinstance(readme.get("file"), str):
            raw_paths.append(readme["file"])
        if isinstance(lic, dict) and isinstance(lic.get("file"), str):
            raw_paths.append(lic["file"])
        lf = project.get("license-files")
        for item in (lf if isinstance(lf, list) else ()):
            if not isinstance(item, str):
                continue
            if any(ch in item for ch in ("*", "?", "[")):
                raw_paths.extend(m.relative_to(directory).as_posix() for m in directory.glob(item) if m.is_file())
            else:
                raw_paths.append(item)
    tool = data.get("tool")
    st = tool.get("setuptools") if isinstance(tool, dict) else None
    if isinstance(st, dict):
        pkgs = st.get("packages")
        find_cfg = pkgs.get("find") if isinstance(pkgs, dict) else None
        where = find_cfg.get("where") if isinstance(find_cfg, dict) else None
        bases = [directory / w for w in where if isinstance(w, str)] if isinstance(where, list) else [directory / "src", directory]
        pdata = st.get("package-data")
        if isinstance(pdata, dict):
            for pkg_name, pats in pdata.items():
                if not isinstance(pkg_name, str) or not isinstance(pats, list):
                    continue
                for base in (b for b in bases if b.is_dir()):
                    roots = [p for p in base.iterdir() if p.is_dir()] if pkg_name == "*" else [base.joinpath(*pkg_name.split("."))]
                    for pr in (r for r in roots if r.is_dir()):
                        for pat in (p for p in pats if isinstance(p, str)):
                            if "\\" in pat or pat.startswith("/") or ".." in pat.split("/"):
                                raise ValueError(f"declared package-data pattern escapes project root: {pat!r}")
                            raw_paths.extend(m.relative_to(directory).as_posix() for m in pr.glob(pat) if m.is_file())
        dfiles = st.get("data-files")
        if isinstance(dfiles, dict):
            for entries in dfiles.values():
                if isinstance(entries, list):
                    raw_paths.extend(x for x in entries if isinstance(x, str))
    root_resolved = directory.resolve()
    declared: set[Path] = set()
    for rel in raw_paths:
        if not rel or Path(rel).is_absolute() or ".." in Path(rel).parts:
            raise ValueError(f"declared build input escapes project root: {rel!r}")
        cand = (directory / rel).resolve()
        if not cand.is_relative_to(root_resolved):
            raise ValueError(f"declared build input escapes project root: {rel!r}")
        if not _is_ordinary_nonlink(directory / rel) or not cand.is_file():
            raise ValueError(f"declared build input is missing or linked: {rel!r}")
        declared.add(cand)
    return declared


_TOP_LEVEL_BUILD_DIRS = frozenset({"build", "dist"})


def _build_tree_hash(directory: Path) -> str:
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
        parts = path.relative_to(directory).parts
        is_decl = path.resolve() in declared_inputs
        if not is_decl and (
            ".test-runs" in parts
            or (len(parts) >= 2 and parts[0] in _TOP_LEVEL_BUILD_DIRS)
            or any(p in nested_ignored for p in parts[:-1])
            or any(p.endswith(".egg-info") for p in parts)
        ):
            continue
        if not _is_ordinary_nonlink(path):
            raise ValueError(f"build input contains a symlink or reparse point: {path}")
        if not path.is_file() or (not is_decl and ((len(parts) == 1 and parts[0] in sidecars) or path.suffix in _PAYLOAD_IGNORE_SUFFIXES)):
            continue
        entries[path.relative_to(directory).as_posix()] = (f"{stat.S_IMODE(path.lstat().st_mode):04o}", hashlib.sha256(path.read_bytes()).hexdigest())
    for ep in sorted(declared_inputs):
        rel = ep.relative_to(directory.resolve()).as_posix()
        if rel not in entries:
            entries[rel] = (f"{stat.S_IMODE(ep.lstat().st_mode):04o}", hashlib.sha256(ep.read_bytes()).hexdigest())
    return _hash_fields(*[f for rel in sorted(entries) for f in (rel, entries[rel][0], entries[rel][1])])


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
            import source_preparation_process as proc
            from artifact_source_build import parse_wheel_identity
            from install_source import MANIFEST, _member, _read
            from promotion_python_artifacts import validate_manifest
            perms = proc.procutil_module("python_cache_permissions")
        except ImportError:
            return index
        completed: list[tuple[int, Path]] = []
        seen_roots: set[Path] = set()
        for raw_root in self._search_roots:
            pr = resolve_private_cache_root(raw_root)
            if pr is None or pr in seen_roots:
                continue
            seen_roots.add(pr)
            try:
                with os.scandir(pr) as entries:
                    for idx, e in enumerate(entries):
                        if self._deadline is not None:
                            preparation._remaining(self._deadline)
                        if idx >= _MAX_SCANDIR_ENTRIES:
                            break
                        if e.name == TOOLCHAIN_CACHE_DIR or not e.is_dir(follow_symlinks=False):
                            continue
                        sib = Path(e.path)
                        if not _is_ordinary_nonlink(sib):
                            continue
                        try:
                            perms.check(sib, private=True)
                            comp = _read(_member(sib, "applications.json"))
                            if (
                                comp.get("schema") == "copilot-extensions.prepared-applications"
                                and type(comp.get("version")) is int and comp["version"] == 1
                                and isinstance(comp.get("snapshots"), dict) and comp["snapshots"]
                            ):
                                completed.append((e.stat(follow_symlinks=False).st_mtime_ns, sib))
                        except (OSError, PermissionError, ValueError):
                            continue
            except OSError:
                continue
        seen_digests: dict[tuple[str, str], set[str]] = {}
        for _mt, sib in sorted(completed, reverse=True)[:_MAX_COMPLETED_SIBLINGS]:
            if self._deadline is not None:
                preparation._remaining(self._deadline)
            try:
                inputs_dir = _member(sib, "inputs")
                manifest_doc = _read(_member(inputs_dir, MANIFEST))
            except (OSError, ValueError):
                continue
            projects = manifest_doc.get("projects")
            if not isinstance(projects, dict):
                continue
            for proj in projects.values():
                if not isinstance(proj, dict):
                    continue
                art, wrel = proj.get("artifact"), proj.get("wheels")
                if not isinstance(art, dict) or not isinstance(wrel, str) or art.get("build_toolchain") != self._toolchain_record:
                    continue
                try:
                    validate_manifest(art)
                except Exception:  # noqa: BLE001
                    continue
                for row in art.get("wheels", ()):
                    if not isinstance(row, dict) or row.get("generator") != self._toolchain_generator:
                        continue
                    fn, sh, dn, srel = row.get("filename"), row.get("sha256"), row.get("name"), row.get("source")
                    if not (isinstance(fn, str) and isinstance(sh, str) and isinstance(dn, str) and isinstance(srel, str)):
                        continue
                    try:
                        wp = _member(inputs_dir, wrel + "/" + fn)
                        if not _is_ordinary_nonlink(wp) or not wp.is_file():
                            continue
                        parsed = parse_wheel_identity(wp, error_type=ValueError, numeric_version=True)
                    except (OSError, ValueError):
                        continue
                    key = (_normalize_dist_name(parsed["name"]), parsed["version"])
                    b = seen_digests.setdefault(key, set())
                    if sh in b or len(b) >= _MAX_CANDIDATES_PER_KEY:
                        continue
                    b.add(sh)
                    index.setdefault(key, []).append(_SiblingWheelCandidate(row, wp, sh, inputs_dir, srel, art, manifest_doc))
        return index

    def _try_cross_run_reuse(
        self, source_dir: Path, out_dir: Path, *, component: str | None, reserved_names: set[str] | None,
    ) -> tuple[Path, str] | None:
        index = self._ensure_sibling_index()
        if not index:
            return None
        try:
            project_tbl = tomllib.loads((source_dir / "pyproject.toml").read_text(encoding="utf-8"))["project"]
            candidates = index.get((_normalize_dist_name(str(project_tbl["name"])), str(project_tbl["version"]).replace("-", ".")))
        except (OSError, UnicodeDecodeError, KeyError, TypeError, ValueError):
            return None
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
            cur_tree = self.build_tree_hash(source_dir)
            cur_res = self._resource_hashes(source_dir, component, candidate_root=self._candidate_root, hash_fn=self.build_tree_hash)
        except (OSError, ValueError, RuntimeError):
            return None
        if self._compatible_tags is None:
            self._compatible_tags = frozenset(sys_tags())
        for cand in candidates:
            if self._deadline is not None:
                preparation._remaining(self._deadline)
            row, filename = cand.row, str(cand.row["filename"])
            if reserved_names is not None and filename in reserved_names:
                raise ArtifactBuildError(
                    f"cached wheel produced {filename!r}, which another source already "
                    "produced earlier in this same invocation -- a real filename collision, not a retry"
                )
            try:
                sib_root = _member(cand.inputs_dir, "source")
                akey = (cand.inputs_dir, str(cand.artifact.get("artifact_id", "")))
                if (ok := self._verified_artifacts.get(akey)) is None:
                    try:
                        with declared_sources(cand.manifest_doc):
                            validate_source_binding(cand.artifact, sib_root)
                        ok = True
                    except (OSError, ValueError, KeyError, TypeError, RuntimeError, PromotionArtifactError, ArtifactBuildError):
                        ok = False
                    self._verified_artifacts[akey] = ok
                if not ok:
                    continue
                sib_dir = _member(sib_root, cand.source_rel)
                if (
                    _build_tree_hash(sib_dir) != cur_tree
                    or self._resource_hashes(sib_dir, component, candidate_root=sib_root, hash_fn=_build_tree_hash) != cur_res
                    or not self._compatible_tags.intersection(parse_tag("-".join(str(row[f]) for f in ("python_tag", "abi_tag", "platform_tag"))))
                ):
                    continue
                dl = self._deadline if self._deadline is not None else time.monotonic() + 600.0
                with retain_wheel_inputs(
                    {filename: cand.wheel_path}, {filename: cand.sha256}, max_wheels=1,
                    max_archive_bytes=128 << 20, max_total_bytes=128 << 20, max_snapshot_bytes=128 << 20, deadline=dl,
                ) as retained:
                    archive = retained.archives[filename]
                    validate_wheel(archive, row, source_dir=source_dir, component=component, candidate_root=self._candidate_root)
                    _assert_toolchain_satisfies_build_requires(source_dir, self._toolchain, deadline=self._deadline)
                    out_dir.mkdir(parents=True, exist_ok=True)
                    dest = out_dir / filename
                    archive.seek(0)
                    with dest.open("wb") as out_s:
                        shutil.copyfileobj(archive, out_s, 1 << 20)
                    retained.verify()
                if _sha256_file(dest) != cand.sha256:
                    dest.unlink(missing_ok=True)
                    continue
                if reserved_names is not None:
                    reserved_names.add(filename)
                return dest, cand.sha256
            except TimeoutError:
                raise
            except (OSError, ValueError, KeyError, TypeError, RuntimeError, ImportError, PromotionArtifactError, ArtifactBuildError):
                continue
        return None

    def try_reuse_or_build(
        self, source_dir: Path, out_dir: Path, *, build_fn: Callable[[], Path],
        reserved_names: set[str] | None, normalize_timestamps: bool,
    ) -> Path:
        component = self._standalone_component(source_dir)
        try:
            key = (self.build_tree_hash(source_dir), self._resource_hashes(source_dir, component, hash_fn=self.build_tree_hash), self._toolchain_lock_id, normalize_timestamps)
        except (OSError, ValueError, RuntimeError):
            self.stats.fresh_builds += 1
            return build_fn()
        if (existing := self._intra_run.get(key)) is not None:
            if (copied := _copy_verified_wheel(existing[0], existing[1], out_dir, reserved_names=reserved_names)) is not None:
                self.stats.intra_run_hits += 1
                return copied
            self._intra_run.pop(key, None)
        if normalize_timestamps and (reused := self._try_cross_run_reuse(source_dir, out_dir, component=component, reserved_names=reserved_names)) is not None:
            self._intra_run[key] = reused
            self.stats.cross_run_hits += 1
            return reused[0]
        built = build_fn()
        self.stats.fresh_builds += 1
        try:
            self._intra_run[key] = (built, _sha256_file(built))
        except OSError:
            pass
        return built


def install_builder_wheel_cache(
    builder: Any, *, toolchain: ToolchainLock, candidate_root: Path, adopter: bool,
    search_roots: tuple[Path, ...], deadline: float | None,
) -> WheelBuildCache | None:
    raw_build_wheel, raw_dir_hash = getattr(builder, "build_wheel", None), getattr(builder, "directory_content_hash", None)
    if not (callable(raw_build_wheel) and callable(raw_dir_hash) and all(hasattr(toolchain, a) for a in ("lock_id", "generator", "record"))):
        return None
    cache = WheelBuildCache(
        toolchain=toolchain, candidate_root=candidate_root, adopter=adopter,
        search_roots=search_roots, deadline=deadline, directory_hash=cast(Callable[[Path], str], raw_dir_hash),
    )

    def cached_build_wheel(
        source_dir: Path, out_dir: Path, *args: Any, toolchain: Any = None,
        reserved_names: set[str] | None = None, offline: bool = False, normalize_timestamps: bool = False, **kwargs: Any,
    ) -> Path:
        def call() -> Path:
            return cast(Path, raw_build_wheel(source_dir, out_dir, *args, toolchain=toolchain, reserved_names=reserved_names, offline=offline, normalize_timestamps=normalize_timestamps, **kwargs))
        if offline or toolchain is not cache._toolchain or not isinstance(source_dir, Path) or not isinstance(out_dir, Path) or not (source_dir / "pyproject.toml").is_file():
            return call()
        return cache.try_reuse_or_build(source_dir, out_dir, build_fn=call, reserved_names=reserved_names, normalize_timestamps=normalize_timestamps)

    builder.build_wheel = cached_build_wheel
    builder.directory_content_hash = cache.directory_hash
    return cache
