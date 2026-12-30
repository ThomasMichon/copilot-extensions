"""Data-only prefetch for the canonical closed-wheel application export.

Also holds the source commit's project-declaration checks that gate the selection.
"""
from __future__ import annotations

import hashlib
import os
import sys
import tarfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import BinaryIO, TYPE_CHECKING, cast

import prepare_runtime_source as preparation
from local_install_hash import Digest, sha256


def _archive_digest(archive: Path, deadline: float) -> bytes:
    with sha256(lambda: preparation._remaining(deadline)) as digest:
        with archive.open("rb") as stream:
            while block := stream.read(1 << 20):
                preparation._remaining(deadline)
                digest.update(block)
        preparation._remaining(deadline)
        result = digest.digest()
    preparation._remaining(deadline)
    return result


class _DigestReader:
    def __init__(self, source: BinaryIO, deadline: float, digest: Digest) -> None:
        self.source = source
        self.deadline = deadline
        self.hash = digest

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
            # tarfile slices the unread buffer tail for each small member.
            with tarfile.open(
                name=str(archive), fileobj=cast(BinaryIO, reader), mode="r|", bufsize=1 << 16,
            ) as stream:
                yield stream, digest
                # Tar iteration ends before padding or trailing data; bind those bytes too.
                while reader.read(1 << 20):
                    pass
        preparation._remaining(deadline)
        final = hasher.digest()
    preparation._remaining(deadline)


def _metadata_paths(archive: Path, deadline: float) -> tuple[tuple[str, ...], bytes]:
    paths = {"pyproject.toml", "bundle/core.json", ".github/plugin/marketplace.json"}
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

    root = catalog.resolve()
    roots = set(metadata)
    pending = list(project_paths)
    seen: set[str] = set()
    while pending:
        preparation._remaining(deadline)
        relative = pending.pop()
        if relative in seen:
            continue
        seen.add(relative)
        project = Path(os.path.abspath(root / relative))
        if project == root or not project.is_relative_to(root):
            raise ValueError("prefetch input is outside the source")
        roots.add(project.relative_to(root).as_posix())
        resources = build_owner_roots(project, root=root)
        if relative in COMPONENTS.values():
            resources.update(standalone_build_resources(relative, source_root=root))
        pending.extend(path.relative_to(root).as_posix() for path in resources)
        if not (project / "pyproject.toml").is_file():
            continue
        for reader in (
            lambda: uer.find_uv_editable_refs(project, resolve_symlinks=False),
            lambda: builder.find_in_tree_lib_sources(project),
        ):
            for entry in reader():
                target = Path(os.path.abspath(project / entry[1]))
                if target == root or not target.is_relative_to(root):
                    raise ValueError("prefetch dependency is outside the source")
                pending.append(target.relative_to(root).as_posix())
    return tuple(sorted(roots))


def verify_project_declaration(
    repository: Path, commit: str, source: Path, deadline: float,
) -> None:
    entry = preparation._git(
        repository, "ls-tree", commit, "--", "pyproject.toml", deadline=deadline,
    )
    declaration = source / "pyproject.toml"
    if not entry:
        if declaration.exists() or declaration.is_symlink():
            raise ValueError("repository project declaration differs from the source commit")
        return
    fields = entry.split()
    if (
        fields[0] not in {"100644", "100755"}
        or declaration.is_symlink() or not declaration.is_file()
    ):
        raise ValueError("repository project declaration differs from the source commit")
    content = declaration.read_bytes()
    digest = hashlib.new("sha1" if len(fields[2]) == 40 else "sha256")
    digest.update(f"blob {len(content)}\0".encode("ascii"))
    digest.update(content)
    if digest.hexdigest() != fields[2]:
        raise ValueError("repository project declaration differs from the source commit")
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

    if (
        not isinstance(projects, tuple) or not projects
        or any(not isinstance(key, str) for key in projects)
        or len(set(projects)) != len(projects)
    ):
        raise ValueError("source selection requires unique declared Python project keys")
    root_manifest = preparation._git(
        repository, "ls-tree", commit, "--", "pyproject.toml", deadline=deadline,
    )
    locations = {}
    if root_manifest:
        if root_manifest.split()[0] not in {"100644", "100755"}:
            raise ValueError("repository project declaration is not ordinary at the source commit")
        locations = project_locations(tomllib.loads(preparation._git(
            repository, "show", f"{commit}:pyproject.toml", deadline=deadline,
        )))
    paths = []
    for key in projects:
        if key.startswith("standalone:") and key[11:] in COMPONENTS:
            relative = COMPONENTS[key[11:]]
        elif _PLUGIN.fullmatch(key):
            relative = locations.get(key, "plugins/" + key)
        else:
            raise ValueError("unsupported selected source project")
        entry = preparation._git(
            repository, "ls-tree", commit, "--", relative + "/pyproject.toml", deadline=deadline,
        )
        if not entry or entry.split()[0] not in {"100644", "100755"}:
            raise ValueError(f"selected Python project is absent or not ordinary at the source commit: {key}")
        paths.append(relative)
    return tuple(paths)


def extract_application(
    archive: Path, destination: Path, *, project_paths: tuple[str, ...],
    projects: tuple[str, ...], deadline: float,
    select: Callable[[Path, tuple[str, ...]], tuple[str, ...]],
) -> None:
    from artifact_source_build import PromotionArtifactError
    from build_toolchain_lock import ArtifactBuildError
    from uv_editable_ref import ManifestUnreadable

    identity = archive.stat()
    metadata, initial = _metadata_paths(archive, deadline)

    def unchanged(observed: bytes | None = None) -> None:
        current = archive.stat()
        if (
            (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns)
            != (identity.st_dev, identity.st_ino, identity.st_size, identity.st_mtime_ns)
            or (observed if observed is not None else _archive_digest(archive, deadline)) != initial
        ):
            raise preparation.SourcePreparationError("Source archive changed during export")

    with preparation._private_work_directory(destination.parent, "export-") as work:
        catalog = work / "catalog"
        catalog.mkdir()
        unchanged(_extract_pass(archive, catalog, deadline=deadline, include_paths=metadata))
        hints: tuple[str, ...] | None = None
        compatibility_errors = (
            OSError, ValueError, ArtifactBuildError, PromotionArtifactError, ManifestUnreadable,
        )
        try:
            hints = _prefetch_paths(catalog, project_paths, metadata, deadline)
        except compatibility_errors:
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
            except (*compatibility_errors, RuntimeError):
                pass
        preparation._remaining(deadline)
        if exported is None:
            unchanged()
            # Closed-wheel Source retains legacy development metadata without building it.
            preparation._extract_archive(archive, destination, deadline=deadline)
            unchanged()
            return
        for relative in exported:
            preparation._remaining(deadline)
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            (candidate / relative).rename(target)
        preparation._remaining(deadline)
        if select(destination, projects) != exported:
            raise preparation.SourcePreparationError("Source export closure changed during export")
        unchanged()
