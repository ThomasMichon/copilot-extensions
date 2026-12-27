"""Source identity of a published application: promotion binds it, a composed tree adopts it."""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import materialize_installer_engine as assets
from promotion_release_scope import load_scope

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib


def normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def source_manifest_in(members: dict[str, Path], helper: str) -> str:
    return (
        ("include " + helper + "\n" if "setup.py" in members else "")
        + ("include _build_runtime_resource.py\n" if "_build_runtime_resource.py" in members else "")
        + "recursive-include src *\n"
    )


def _identity_owner() -> tuple[Any, Any]:
    """The trusted source-identity and fingerprint modules."""
    from standalone_python_artifacts import TRUSTED_ROOT

    previous = sys.path[:]
    try:
        sys.path.insert(0, str(TRUSTED_ROOT / "libs/versioned-runtime"))
        import versioned_runtime_identity as owner
        import versioned_runtime_fingerprint as fingerprints
    finally:
        sys.path[:] = previous
    return owner, fingerprints


def _refuse_links(name: str, paths: Iterable[Path]) -> None:
    """Fail closed on a symbolic link or Windows reparse point among ``paths``."""
    for current in paths:
        info = current.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError(f"published application {name} must not contain links: {current}")


def _refuse_uncovered(name: str, application: Path, owner: Any) -> None:
    """Refuse what the assembly digest skips, so a verified digest covers the whole application.

    The digest walks every file except generated and cache names, bytecode, the identity file
    and a root provenance sidecar. A published application carries none of them; copying one
    would put bytes in the adopted project that no digest vouches for.
    """
    for directory, directories, files in os.walk(application):
        current = Path(directory)
        project_root = (current / "pyproject.toml").is_file()
        uncovered = [
            current / entry for entry in directories
            if entry in owner._GENERATED or entry.endswith(".egg-info")
            or (project_root and entry in ("build", "dist"))
        ] + [
            current / entry for entry in files
            if entry.endswith((".pyc", ".pyo"))
            or (current == application and entry == "snapshot-provenance.json")
        ]
        if uncovered:
            raise ValueError(
                f"published application {name} carries content outside its source identity: "
                f"{min(uncovered).relative_to(application).as_posix()}"
            )


def bind(root: Path, source: Path, name: str, source_commit: str, source_tree: str) -> str:
    """Write the source-qualified identity of the emitted ``apps/<name>``."""
    application = root / "apps" / name
    target = application / "runtime-source.json"
    if problem := assets.derived_path_problem(target, root, required=False):
        raise ValueError(problem)
    if target.exists():
        raise ValueError("application source association already exists")
    _refuse_links(name, (application, *application.rglob("*")))
    scope = load_scope(root)
    if scope is not None and (stray := sorted(
        path.relative_to(root).as_posix() for path in application.rglob("*")
        if path.is_file() and not scope.released(path.relative_to(root).as_posix())
    )):
        raise ValueError("application source carries paths outside the release scope: " + stray[0])
    owner, fingerprints = _identity_owner()
    metadata = tomllib.loads((application / "pyproject.toml").read_text(encoding="utf-8"))
    project = metadata.get("project")
    declared = tomllib.loads((source / "pyproject.toml").read_text(encoding="utf-8")).get("project")
    project_name = project.get("name") if isinstance(project, dict) else None
    version = project.get("version") if isinstance(project, dict) else None
    source_name = declared.get("name") if isinstance(declared, dict) else None
    if (
        not isinstance(project_name, str) or not isinstance(source_name, str)
        or normalized(project_name) != normalized(source_name)
        or not isinstance(version, str)
    ):
        raise ValueError("application source project identity is invalid")
    digest = owner.assembly_hash(
        application, native_path=fingerprints.native_path,
        fingerprint=fingerprints.fingerprint_source,
    )
    identity = owner.SourceIdentity(
        name, version, source_commit, source_tree, digest,
        owner.runtime_version(version, source_commit, digest),
    )
    document = identity.document()
    owner.parse_source_identity(document, package_version=version, plugin=name)
    target.write_text(json.dumps(document, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    return f"OK   {target} (source-qualified application identity)"


def adopt(
    root: Path, project: Path, name: str, *, source_commit: str, source_tree: str, bound: bool = True,
) -> None:
    """Replace ``project`` with the published ``apps/<name>`` after proving its identity.

    The application must be byte-exact to its own digest and carry nothing the digest skips.
    ``bound=False`` skips only the check that it is bound to this composed source: a finalized
    Main carries the application bound to the promotion that produced it, and the caller then
    rebinds those same bytes to Main's commit. That is safe because the digest verified here
    covers the complete application, so the rebinding recomputes the identical digest.
    """
    application = root / "apps" / name
    if not application.is_dir():
        raise ValueError(f"declared application {name} is not published")
    parts = project.absolute().relative_to(root).parts
    chain = (root.joinpath(*parts[:count]) for count in range(1, len(parts) + 1))
    _refuse_links(name, (application, *application.rglob("*"), *chain))
    owner, fingerprints = _identity_owner()
    _refuse_uncovered(name, application, owner)
    try:
        version = tomllib.loads(
            (application / "pyproject.toml").read_text(encoding="utf-8")
        )["project"]["version"]
        document = json.loads((application / "runtime-source.json").read_text(encoding="utf-8"))
        identity = owner.parse_source_identity(document, package_version=version, plugin=name)
        digest = owner.assembly_hash(
            application, native_path=fingerprints.native_path,
            fingerprint=fingerprints.fingerprint_source,
        )
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise ValueError(f"published application {name} has no valid source identity: {error}") from error
    if bound and (identity.source_commit, identity.source_tree) != (source_commit, source_tree):
        raise ValueError(f"published application {name} is bound to another source")
    if digest != identity.assembly_hash:
        raise ValueError(f"published application {name} does not match its source identity")
    shutil.rmtree(project)
    shutil.copytree(application, project, symlinks=True)
