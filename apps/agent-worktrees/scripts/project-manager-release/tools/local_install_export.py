"""Data-only prefetch for the canonical closed-wheel application export.

Also holds the source commit's project-declaration checks that gate the selection.
"""
from __future__ import annotations

import hashlib
import os
import sys
import tarfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import BinaryIO, TYPE_CHECKING, cast

import prepare_runtime_source as preparation
from local_install_hash import Digest, sha256


def _archive_digest(archive: Path, deadline: float) -> bytes:
    with sha256(lambda: preparation._remaining(deadline)) as d, archive.open("rb") as s:
        while block := s.read(1 << 20):
            preparation._remaining(deadline); d.update(block)
        preparation._remaining(deadline); res = d.digest()
    preparation._remaining(deadline)
    return res


class _DigestReader:
    def __init__(self, source: BinaryIO, deadline: float, digest: Digest) -> None:
        self.source, self.deadline, self.hash = source, deadline, digest

    def read(self, size: int = -1) -> bytes:
        preparation._remaining(self.deadline)
        block = self.source.read(size)
        self.hash.update(block)
        return block


@contextmanager
def _archive_pass(
    archive: Path, deadline: float,
) -> Iterator[tuple[tarfile.TarFile, Callable[[], bytes]]]:
    final: bytes | None = None
    with sha256(lambda: preparation._remaining(deadline)) as hasher:
        def digest() -> bytes:
            return final if final is not None else hasher.digest()

        with archive.open("rb") as source:
            reader = _DigestReader(source, deadline, hasher)
            with tarfile.open(name=str(archive), fileobj=cast(BinaryIO, reader), mode="r|", bufsize=1 << 16) as stream:
                yield stream, digest
                while reader.read(1 << 20):
                    pass
        preparation._remaining(deadline); final = hasher.digest()
    preparation._remaining(deadline)


_META_FILES = frozenset({"pyproject.toml", "bundle/core.json", ".github/plugin/marketplace.json"})
_PATHSPEC_LIMIT = 20_000


def _is_meta(path: str) -> bool:
    return path in _META_FILES or PurePosixPath(path).name in {"pyproject.toml", "setup.py"}


def _metadata_paths(archive: Path, deadline: float) -> tuple[tuple[str, ...], bytes]:
    paths = set(_META_FILES)
    with _archive_pass(archive, deadline) as (stream, digest):
        for member in stream:
            preparation._remaining(deadline)
            if PurePosixPath(member.name).name in {"pyproject.toml", "setup.py"}:
                paths.add(member.name)
    return tuple(sorted(paths)), digest()


def _extract_pass(
    archive: Path, destination: Path, *, deadline: float, include_paths: tuple[str, ...],
) -> bytes:
    with _archive_pass(archive, deadline) as (stream, digest):
        preparation._extract_archive(
            archive, destination, deadline=deadline, include_paths=include_paths,
            archive_stream=stream,
        )
    return digest()


def _prefetch_paths(
    catalog: Path, project_paths: tuple[str, ...], metadata: tuple[str, ...],
    deadline: float,
) -> tuple[str, ...]:
    import build_python_artifacts as builder
    import uv_editable_ref as uer
    from plugin_runtime_resources import build_owner_roots
    from standalone_consumers import standalone_build_resources
    from standalone_python_artifacts import COMPONENTS

    root, roots, pending = catalog.resolve(), set(metadata), list(project_paths)
    seen: set[str] = set()
    while pending:
        preparation._remaining(deadline)
        rel = pending.pop()
        if rel in seen:
            continue
        seen.add(rel)
        proj = Path(os.path.abspath(root / rel))
        if proj == root or not proj.is_relative_to(root):
            raise ValueError("prefetch input is outside the source")
        roots.add(proj.relative_to(root).as_posix())
        res = build_owner_roots(proj, root=root)
        if rel in COMPONENTS.values():
            res.update(standalone_build_resources(rel, source_root=root))
        pending.extend(p.relative_to(root).as_posix() for p in res)
        if not (proj / "pyproject.toml").is_file():
            continue
        for reader in (
            lambda: uer.find_uv_editable_refs(proj, resolve_symlinks=False),
            lambda: builder.find_in_tree_lib_sources(proj),
        ):
            for entry in reader():
                tgt = Path(os.path.abspath(proj / entry[1]))
                if tgt == root or not tgt.is_relative_to(root):
                    raise ValueError("prefetch dependency is outside the source")
                pending.append(tgt.relative_to(root).as_posix())
    return tuple(sorted(roots))


_ORDINARY = frozenset({"100644", "100755"})


def verify_project_declaration(
    repository: Path, commit: str, source: Path, deadline: float,
) -> None:
    err = "repository project declaration differs from the source commit"
    entry = preparation._git(repository, "ls-tree", commit, "--", "pyproject.toml", deadline=deadline)
    decl = source / "pyproject.toml"
    if not entry:
        if decl.exists() or decl.is_symlink():
            raise ValueError(err)
        return
    fields = entry.split()
    if fields[0] not in _ORDINARY or decl.is_symlink() or not decl.is_file():
        raise ValueError(err)
    content = decl.read_bytes()
    h = hashlib.new("sha1" if len(fields[2]) == 40 else "sha256")
    h.update(f"blob {len(content)}\0".encode("ascii")); h.update(content)
    if h.hexdigest() != fields[2]:
        raise ValueError(err)
    preparation._remaining(deadline)
    from application_sources import declared_projects
    declared_projects(source)


def selected_project_paths(
    repository: Path, commit: str, projects: tuple[str, ...] | None, deadline: float,
) -> tuple[str, ...] | None:
    if projects is None:
        return None
    from promotion_python_artifacts import _PLUGIN
    from standalone_python_artifacts import COMPONENTS
    from application_sources import project_locations
    if TYPE_CHECKING:
        if sys.version_info >= (3, 11):
            import tomllib
        else:
            import tomli as tomllib
    else:
        from application_sources import tomllib

    if not isinstance(projects, tuple) or not projects or any(not isinstance(k, str) for k in projects) or len(set(projects)) != len(projects):
        raise ValueError("source selection requires unique declared Python project keys")
    rm = preparation._git(repository, "ls-tree", commit, "--", "pyproject.toml", deadline=deadline)
    locs: dict[str, str] = {}
    if rm:
        if rm.split()[0] not in _ORDINARY:
            raise ValueError("repository project declaration is not ordinary at the source commit")
        locs = project_locations(tomllib.loads(preparation._git(repository, "show", f"{commit}:pyproject.toml", deadline=deadline)))
    paths: list[str] = []
    for k in projects:
        if k.startswith("standalone:") and k[11:] in COMPONENTS:
            rel = COMPONENTS[k[11:]]
        elif _PLUGIN.fullmatch(k):
            rel = locs.get(k, "plugins/" + k)
        else:
            raise ValueError("unsupported selected source project")
        e = preparation._git(repository, "ls-tree", commit, "--", rel + "/pyproject.toml", deadline=deadline)
        if not e or e.split()[0] not in _ORDINARY:
            raise ValueError(f"selected Python project is absent or not ordinary at the source commit: {k}")
        paths.append(rel)
    return tuple(paths)


def _rename_with_retry(src: Path, dst: Path, *, deadline: float) -> None:
    until, delay = min(deadline, time.monotonic() + 5.0), 0.05
    while True:
        try:
            src.rename(dst); return
        except PermissionError as exc:
            if os.name != "nt" or getattr(exc, "winerror", None) not in {5, 32} or time.monotonic() >= until:
                raise
            time.sleep(min(delay, max(0.0, until - time.monotonic())))
            delay = min(delay * 2.0, 0.5)


class _ScopedArchiveIncomplete(Exception):
    pass


def _metadata_pathspecs(meta: tuple[str, ...], dirs: set[str]) -> tuple[str, ...] | None:
    if sum(len(p) + 1 for p in meta) <= _PATHSPEC_LIMIT:
        return meta
    # A Git glob matching a directory also includes its contents.
    if any(_is_meta(p) for p in dirs):
        return None
    names = {PurePosixPath(p).name for p in meta}
    patterns = [f":(glob)**/{name}" for name in ("pyproject.toml", "setup.py") if name in names]
    return (*patterns, *(p for p in meta if p in _META_FILES and p != "pyproject.toml"))


def scoped_archive_paths(
    repository: Path, commit: str, *, project_paths: tuple[str, ...], work_parent: Path, deadline: float,
) -> tuple[str, ...] | None:
    """Return minimal Git archive pathspecs for a closed-wheel export, or None."""
    from artifact_source_build import PromotionArtifactError
    from build_toolchain_lock import ArtifactBuildError
    from uv_editable_ref import ManifestUnreadable
    import inspect

    if "paths" not in inspect.signature(preparation._archive).parameters:
        return None
    files = {p for p in preparation._git(repository, "ls-tree", "-r", "-z", "--name-only", commit, deadline=deadline).split("\0") if p}
    if not files:
        return None
    dirs = {"/".join(parts[:i]) for p in files for parts in (p.split("/"),) for i in range(1, len(parts))}
    meta = tuple(sorted(p for p in files if _is_meta(p)))
    selectors = _metadata_pathspecs(meta, dirs)
    if not selectors:
        return None
    with preparation._private_work_directory(work_parent, "prefetch-") as work:
        tar_p, cat = work / "m.tar", work / "c"
        cat.mkdir()
        try:
            preparation._archive(repository, commit, tar_p, deadline=deadline, paths=selectors)
            preparation._extract_archive(tar_p, cat, deadline=deadline)
            hints = _prefetch_paths(cat, project_paths, meta, deadline)
        except (OSError, ValueError, ArtifactBuildError, PromotionArtifactError, ManifestUnreadable):
            return None
    kept, kept_dirs = [], set()
    for item in sorted((p for p in hints if p in files or p in dirs), key=lambda v: (v.count("/"), v)):
        parts = item.split("/")
        if not any("/".join(parts[:i]) in kept_dirs for i in range(1, len(parts))):
            kept.append(item)
            if item in dirs:
                kept_dirs.add(item)
    scoped = tuple(sorted(kept))
    return scoped if scoped and sum(len(p) + 1 for p in scoped) <= _PATHSPEC_LIMIT else None


def extract_application(
    archive: Path, destination: Path, *, project_paths: tuple[str, ...],
    projects: tuple[str, ...], deadline: float,
    select: Callable[[Path, tuple[str, ...]], tuple[str, ...]],
    allow_full_fallback: bool = True,
) -> None:
    from artifact_source_build import PromotionArtifactError
    from build_toolchain_lock import ArtifactBuildError
    from uv_editable_ref import ManifestUnreadable

    id0 = archive.stat()
    metadata, initial = _metadata_paths(archive, deadline)

    def unchanged(observed: bytes | None = None) -> None:
        c = archive.stat()
        if (c.st_dev, c.st_ino, c.st_size, c.st_mtime_ns) != (id0.st_dev, id0.st_ino, id0.st_size, id0.st_mtime_ns) or (
            observed if observed is not None else _archive_digest(archive, deadline)
        ) != initial:
            raise preparation.SourcePreparationError("Source archive changed during export")

    with preparation._private_work_directory(destination.parent, "export-") as work:
        catalog = work / "catalog"; catalog.mkdir()
        unchanged(_extract_pass(archive, catalog, deadline=deadline, include_paths=metadata))
        hints: tuple[str, ...] | None = None
        compat = (OSError, ValueError, ArtifactBuildError, PromotionArtifactError, ManifestUnreadable)
        try:
            hints = _prefetch_paths(catalog, project_paths, metadata, deadline)
        except compat:
            pass
        preparation._remaining(deadline)
        exported: tuple[str, ...] | None = None
        candidate = work / "candidate"
        if hints is not None:
            candidate.mkdir()
            unchanged(_extract_pass(archive, candidate, deadline=deadline, include_paths=hints))
            try:
                exported = select(candidate, projects)
            except preparation.SourcePreparationError:
                raise
            except (*compat, RuntimeError):
                pass
        preparation._remaining(deadline)
        unchanged()
        if exported is None:
            if not allow_full_fallback:
                raise _ScopedArchiveIncomplete()
            preparation._extract_archive(archive, destination, deadline=deadline)
            unchanged()
            return
        for rel in exported:
            preparation._remaining(deadline)
            tgt = destination / rel; tgt.parent.mkdir(parents=True, exist_ok=True)
            _rename_with_retry(candidate / rel, tgt, deadline=deadline)
        preparation._remaining(deadline)
        if select(destination, projects) != exported:
            raise preparation.SourcePreparationError("Source export closure changed during export")
        unchanged()
