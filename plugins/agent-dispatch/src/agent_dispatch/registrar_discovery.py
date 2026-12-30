"""Registrar discovery -- pointers to declaration locations + aggregation (Phase 2).

:mod:`agent_dispatch.registrar` is **pure** (a decoded mapping -> a
:class:`~agent_dispatch.registrar.ProfileDeclaration`). This module is the **I/O
layer** that finds and reads declaration *documents*:

* a cache-populate-style **pointer registry** -- a system, service, or repo records
  a lightweight *pointer* to a directory of declarations in its own footprint, and
  the supervisor aggregates every pointer (vision: *declarative-discovered-registrar*);
* the **in-repo** convention -- a repo carries its supervised work with its
  code under ``.copilot-extensions/agent-dispatch/registrar/`` (with legacy
  ``.agent-dispatch/registrar/`` fallback), so it lights up on repo-sync and
  winds down when the repo (or declaration) is gone;
* the **aggregation** that reads every pointed location into the declared profile set
  the singleton supervisor reconciles.

There is **one source of truth** -- the declared documents. The pointer registry is a
thin index of *where to look*, not a second copy of the declarations. Persistence is a
single JSON file so ``registrar add-pointer`` (the CLI, a later slice) is a thin writer
over it.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
import logging
import os
import re
import stat
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any

from dropin_registry import Finding, ScanAuthority, WarningTracker
from plugin_activation import ActivationReport

from . import repo_config
from .install_paths import install_dir as dispatch_install_dir
from .registrar import ProfileDeclaration, RegistrarError
from .registrar_configuration import (
    ConfiguredSupervisorCohort,
    RegistrarIndeterminateError,
    observe_configured_supervisors,
    read_pointer_registry,
    write_pointer_registry,
)
from .registrar_document import expand_declaration_document  # noqa: F401 -- public validation seam
from .registrar_observations import (
    ReadStatus, RegistrarObservationError, RegistrarSourceObservation, TrustedDiscovery,
    observe_trusted, observed_repo_directories,
)
from .repository_resources import (
    RepositoryResourceSnapshot,
    active_repository_resource_snapshot,
    is_repository_resource,
    registered_repository_root,
)
from .registrar_pointer import Pointer
from .registrar_source_revision import DocumentReads, record_document_read
from .registrar_lane_aliases import (  # noqa: F401 -- re-exported for existing call sites/tests
    ENFORCE_REGISTERED_REPOS_ENV,
    _derive_git_remote_alias,
    agent_backed_enforcement_enabled,
    known_lane_aliases,
)

if TYPE_CHECKING:
    from .registrar_registry import CombinedRegistrarReport, RegistrarCandidate

#: The in-repo convention: a repo declares its supervised work here, discovered
#: on sync. Relative to the repo root.
INREPO_SUBDIR = str(repo_config.CANONICAL_REPO_CONFIG_DIR / "registrar")
LEGACY_INREPO_SUBDIR = str(repo_config.LEGACY_REPO_CONFIG_DIR / "registrar")

#: Declaration document suffixes, in precedence order (YAML-primary, JSON accepted).
_DECL_SUFFIXES = (".yaml", ".yml", ".json")

#: Env override for the registrar state dir (parity with the run-dir override), so a
#: test or an alternate deployment can relocate the pointer registry.
REGISTRAR_DIR_ENV = "AGENT_DISPATCH_REGISTRAR_DIR"
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
log = logging.getLogger(__name__)


def _is_reparse(info: os.stat_result) -> bool:
    return bool(
        getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
        or getattr(info, "st_reparse_tag", 0)
    )


def registrar_dir() -> Path:
    """The directory holding the pointer registry (``~/.agent-dispatch/registrar``)."""
    override = os.environ.get(REGISTRAR_DIR_ENV)
    if override:
        return Path(override).expanduser()
    return dispatch_install_dir() / "registrar"


def pointers_file(base: Path | None = None) -> Path:
    """Path of the pointer-registry JSON file."""
    return (base or registrar_dir()) / "pointers.json"


def repo_pointer(
    repo_root: str | Path, *, name: str | None = None, owner: str | None = None
) -> Pointer:
    """Build the in-repo pointer for ``repo_root``.

    Auto-derives a canonical lane alias from ``repo_root``'s own ``origin``
    remote when one is resolvable (best-effort; empty otherwise -- callers
    needing the agent-backed-repo check to recognize this pointer under a
    *different* host alias than its own remote must add it explicitly via
    :func:`add_pointer`'s ``aliases``).
    """
    root = Path(repo_root).expanduser()
    derived = _derive_git_remote_alias(root)
    return Pointer(
        name=name or root.name,
        location=str(root),
        kind="repo",
        owner=owner,
        aliases=(derived,) if derived else (),
    )


# -- pointer-registry persistence (the thin index) ---------------------------

def _load_pointers_with_authority(
    base: Path | None = None,
) -> tuple[ScanAuthority, list[Pointer]]:
    """Read pointers and report absence from the same filesystem operation."""
    observed = read_pointer_registry(pointers_file(base))
    return observed.authority, list(observed.pointers)


def load_pointers(base: Path | None = None) -> list[Pointer]:
    """Read the persisted pointer registry (empty when the file is absent)."""
    return _load_pointers_with_authority(base)[1]


def save_pointers(pointers: Iterable[Pointer], base: Path | None = None) -> Path:
    """Serialize pointer writes without replacing configured supervisor intent."""
    with _pointer_transaction(base):
        return write_pointer_registry(pointers, pointers_file(base))


_UNSET: Any = object()


@contextmanager
def _pointer_transaction(base: Path | None = None) -> Iterator[None]:
    from .single_instance import SingleInstance

    lock = SingleInstance(pointers_file(base).with_suffix(".lock"))
    deadline = time.monotonic() + 5
    while not lock.acquire():
        if time.monotonic() >= deadline:
            raise RegistrarError("pointer registry is being changed; retry")
        time.sleep(0.05)
    try:
        yield
    finally:
        lock.release()


def ensure_pointer(pointer: Pointer, base: Path | None = None) -> Pointer:
    """Add an exact pointer without retargeting an existing source; retry-safe."""
    Pointer.from_dict(pointer.to_dict())
    with _pointer_transaction(base):
        pointers = load_pointers(base)
        existing = [p for p in pointers if p.name == pointer.name]
        if existing:
            if existing != [pointer]:
                raise RegistrarError(f"pointer {pointer.name!r} collides with another source")
        else:
            write_pointer_registry([*pointers, pointer], pointers_file(base))
        return pointer


def add_pointer(
    name: str,
    location: str | Path | None = None,
    *,
    kind: str = "dir",
    owner: str | Any | None = _UNSET,
    aliases: Iterable[str] | None = None,
    base: Path | None = None,
    repository: str | None = None,
) -> Pointer:
    """Serialize a pointer read-modify-write, preserving unrelated sources."""
    with _pointer_transaction(base):
        return _add_pointer(
            name, location, kind=kind, owner=owner, aliases=aliases,
            base=base, repository=repository,
        )


def _add_pointer(
    name: str,
    location: str | Path | None = None,
    *,
    kind: str = "dir",
    owner: str | Any | None = _UNSET,
    aliases: Iterable[str] | None = None,
    base: Path | None = None,
    repository: str | None = None,
) -> Pointer:
    """Add (or replace) a pointer by ``name`` and persist. Returns the stored pointer.

    Idempotent: re-adding the same ``name`` with the same target is a no-op; re-adding
    with a *different* target replaces it (the pointer index has one entry per name).

    ``aliases`` are canonical lane identities (see :class:`Pointer`) this
    ``repo``-kind pointer is agent-backed for. Pass them explicitly whenever a
    lane is known under a host alias that doesn't match ``location``'s own git
    remote (e.g. a reverse-proxy alias or a bare ``owner/name`` form alongside
    the real origin remote). Passing ``aliases=None`` (the default) **preserves
    an existing pointer's own aliases** rather than re-deriving and silently
    discarding them, *provided* ``location`` and ``kind`` are unchanged from
    the current record -- an explicit ``aliases`` argument always replaces
    them, and any change of ``location``/``kind`` always re-derives/resets
    them (preserving a prior target's aliases across a genuine retarget would
    leave an old repo lane wrongly authorized). For a brand-new ``kind="repo"``
    pointer, or an existing one being retargeted, with no ``aliases`` given,
    one is auto-derived from ``location``'s own ``origin`` remote on a
    best-effort basis (never fatal if that fails -- the pointer is just not
    recognized as backing any lane until an alias is added).

    ``owner`` follows the identical same-target-preservation rule: omitting it
    entirely (the default) preserves the current record's ``owner`` when
    ``location``/``kind`` are unchanged -- re-registering to only add an
    alias must never silently clear an existing declared owner. Pass
    ``owner=None`` explicitly to clear it, or any string to set/replace it.
    """
    if not name or not all(c.isalnum() or c in "-_" for c in name):
        raise RegistrarError(f"pointer name {name!r}: use only letters, digits, '-' and '_'")
    if repository is not None:
        if location is not None or kind != "repo":
            raise RegistrarError("registered repository pointer requires kind 'repo' without location")
        target = registered_repository_root(repository)
        resolved_location = ""
    else:
        if location is None:
            raise RegistrarError("pointer location is required without a registered repository")
        target = Path(location).expanduser()
        resolved_location = str(target)
    existing = load_pointers(base)
    current = next((p for p in existing if p.name == name), None)
    if (
        current is not None and current.repository is not None
        and repository is None and current.kind == kind == "repo"
    ):
        try:
            same_root = target.resolve(strict=True) == current.repo_root()
        except (OSError, RuntimeError) as exc:
            raise RegistrarError(f"pointer {name!r} legacy target could not be verified: {exc}") from exc
        if not same_root:
            raise RegistrarError(
                f"pointer {name!r} uses a registered repository; retarget it by "
                "repository name, not by a checkout path"
            )
        repository = current.repository
        resolved_location = ""
    retargeted = current is not None and (
        current.location != resolved_location or current.kind != kind
        or current.repository != repository
    )
    if (
        retargeted and current is not None and current.kind == kind == "repo"
        and current.repository is None and repository is not None
    ):
        try:
            retargeted = Path(current.location).expanduser().resolve(strict=True) != target
        except (OSError, RuntimeError) as exc:
            raise RegistrarError(
                f"pointer {name!r} legacy target is unavailable; verify migration "
                f"provenance before changing its repository identity: {exc}"
            ) from exc
    if owner is _UNSET:
        resolved_owner = current.owner if (current is not None and not retargeted) else None
        if (
            current is not None and not retargeted
            and current.repository is None and repository is not None
        ):
            resolved_owner = current.effective_owner()
    else:
        resolved_owner = owner
    if aliases is not None:
        from .identity import canonicalize_remote

        normalized_aliases: list[str] = []
        for alias in aliases:
            canonical = canonicalize_remote(alias)
            if not canonical:
                raise RegistrarError(f"pointer alias {alias!r} is not a valid canonical lane")
            normalized_aliases.append(canonical)
        alias_tuple = tuple(dict.fromkeys(normalized_aliases))  # de-dup, keep order
    elif current is not None and not retargeted:
        alias_tuple = current.aliases  # same target -- preserve, never silently discard
    elif kind == "repo":
        derived = _derive_git_remote_alias(target)
        alias_tuple = (derived,) if derived else ()
    else:
        alias_tuple = ()
    pointer = Pointer(
        name=name, location=resolved_location, kind=kind, owner=resolved_owner,
        aliases=alias_tuple, repository=repository,
    )
    Pointer.from_dict(pointer.to_dict())  # validate kind/shape via the loader
    if current == pointer:
        return pointer  # truly idempotent: identical entry, don't rewrite the file
    others = [p for p in existing if p.name != name]
    write_pointer_registry([*others, pointer], pointers_file(base))
    return pointer


def remove_pointer(name: str, base: Path | None = None) -> bool:
    """Remove a pointer by ``name``. Returns True if one was removed."""
    with _pointer_transaction(base):
        pointers = load_pointers(base)
        kept = [p for p in pointers if p.name != name]
        if len(kept) == len(pointers):
            return False
        write_pointer_registry(kept, pointers_file(base))
        return True


# -- reading declaration documents -------------------------------------------

def _decode(text: str, suffix: str, *, where: str) -> Mapping[str, Any]:
    """Decode one declaration document by suffix (YAML-primary, JSON accepted)."""
    if suffix == ".json":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise RegistrarError(f"{where}: invalid JSON: {exc}") from exc
    else:  # .yaml / .yml
        from . import registrar_doc_cache

        try:
            import yaml  # lazy: only YAML documents need it
        except ModuleNotFoundError as exc:  # pragma: no cover - environment-dependent
            raise RegistrarError(f"{where}: reading a YAML declaration requires PyYAML; install it or use JSON") from exc
        try:
            data = registrar_doc_cache.yaml_safe_load(text)
        except yaml.YAMLError as exc:
            raise RegistrarError(f"{where}: invalid YAML: {exc}") from exc
    if not isinstance(data, Mapping):
        raise RegistrarError(f"{where}: a declaration document must be a mapping, got {type(data).__name__}")
    return data


def _resolve_declaration_paths(
    declaration: ProfileDeclaration, directory: Path
) -> ProfileDeclaration:
    if declaration.kind != "emitter":
        return declaration
    spec = dict(declaration.spec)
    cwd = spec.get("cwd")
    if is_repository_resource(cwd):
        return declaration
    is_absolute = (
        Path(cwd).is_absolute()
        or PurePosixPath(cwd).is_absolute()
        or PureWindowsPath(cwd).is_absolute()
    ) if isinstance(cwd, str) else False
    if not isinstance(cwd, str) or not cwd or is_absolute:
        return declaration
    spec["cwd"] = str((directory / cwd).resolve())
    return replace(declaration, spec=spec)


def _field_defining_hop_is_cross_repo(
    field: str,
    ref: object,
    *,
    base_dir: Path,
    repo_root: Path,
    _chain: tuple[str, ...] = (),
    snapshot: RepositoryResourceSnapshot | None = None,
    _base_resource: str | None = None,
    activation: Any = None,
    expected_context: Mapping[str, Any] | None = None,
) -> bool:
    """Walk an ``extends:`` chain to find the *nearest* hop that actually
    defines ``field`` in its own raw ``forge`` mapping, and report whether
    that hop lives outside ``repo_root`` -- never merely whether *some*
    hop somewhere in the chain is cross-repo. For a chain such as ``leaf
    (repo A) -> mid (repo A, defines forge.command) -> base (repo B)``,
    `mid`'s own same-repo definition is what the leaf actually inherits;
    `base`'s unrelated repo never enters into it, so this must stop at
    `mid` rather than keep walking to `base`. Returns ``False`` (not
    cross-repo) once a same-repo hop defines the field, or once the
    field is never defined anywhere in the chain at all (a missing-field
    error, if any, is `validate_script_forge_config`'s own to raise).

    Mirrors ``registrar_recipes._resolve_extends_tracking_cwd_origin``'s
    own chain-walking shape (ref resolution, cycle/depth guards via
    ``_chain``) but only to answer this one per-field provenance question
    -- it never resolves placeholders or merges fields, so it carries
    none of that function's own substitution/merge logic or risk.
    """
    if not isinstance(ref, str) or not ref:
        return False  # malformed; let resolve_extends raise its own clear error later
    from .registrar_recipes import (
        _MAX_CHAIN_DEPTH, _ref_identity,
    )
    from .registrar_recipe_io import read_resolved_recipe
    from .repository_resources import relative_repository_resource, split_repository_resource

    if (
        _base_resource is not None and not ref.startswith(("global:", "plugin:", "repo:"))
        and not PurePosixPath(ref).is_absolute() and not PureWindowsPath(ref).is_absolute()
    ):
        ref = relative_repository_resource(_base_resource, ref)
    snapshot = snapshot or RepositoryResourceSnapshot(execution=False)
    identity, ref_path = _ref_identity(
        ref, base_dir=base_dir, snapshot=snapshot, activation=activation,
    )
    if identity in _chain or len(_chain) >= _MAX_CHAIN_DEPTH:
        # A cyclic/too-deep chain is `resolve_extends`'s own error to
        # raise later -- don't manufacture a different one here.
        return False
    # `ref_path is None` only for a `global:` recipe (no on-disk file) --
    # always outside this repo, by definition.
    hop_is_cross_repo = ref_path is None or not (
        ref_path == repo_root or repo_root in ref_path.parents
    )
    template = read_resolved_recipe(
        identity, ref_path, ref=ref, base_dir=base_dir, expected_context=expected_context,
    )
    if not isinstance(template, Mapping):
        return False
    hop_forge = template.get("forge")
    hop_forge = hop_forge if isinstance(hop_forge, Mapping) else {}
    if field in hop_forge:
        return hop_is_cross_repo
    if "extends" not in template:
        return False
    next_base_dir = ref_path.parent if ref_path is not None else base_dir
    next_base_resource = None
    if is_repository_resource(ref):
        name, relative = split_repository_resource(ref)
        next_base_resource = f"repo:{name}:{PurePosixPath(relative).parent}"
    return _field_defining_hop_is_cross_repo(
        field,
        template.get("extends"),
        base_dir=next_base_dir,
        repo_root=repo_root,
        _chain=(*_chain, identity),
        snapshot=snapshot,
        _base_resource=next_base_resource,
        activation=activation,
        expected_context=expected_context,
    )


def read_declaration_file_set(
    path: str | Path,
    *,
    allow_plugin_companion: bool = False,
    repo_root: str | Path | None = None,
    document_reads: DocumentReads | None = None,
) -> tuple[ProfileDeclaration, ...]:
    """Read one document and expand it into one or more runtime declarations.

    ``repo_root``, when known, is the repository this declaration file
    belongs to -- threaded through a repository-issue-loop's expansion so its
    named ``worker_identity`` resolves relative to that repo.
    """
    p = Path(path).expanduser()
    if p.suffix not in _DECL_SUFFIXES:
        raise RegistrarError(
            f"{p}: unrecognized declaration suffix {p.suffix!r}; "
            f"expected one of {list(_DECL_SUFFIXES)}"
        )
    from . import registrar_doc_cache

    try:
        text, data = registrar_doc_cache.read_and_decode_document(p, p.suffix, lambda raw, suf: _decode(raw, suf, where=str(p)))
    except UnicodeError as exc:
        raise RegistrarError(f"{p}: invalid declaration encoding: {exc}") from exc
    except OSError as exc:
        raise RegistrarIndeterminateError(f"{p}: declaration could not be read: {exc}") from exc
    record_document_read(document_reads, p, text)
    if document_reads is not None and "extends" in data:
        # Recipe dependencies are not part of this directory's revision proof.
        document_reads[p.resolve()] = None
    if data.get("kind") == "user-worker-instance":
        from .worker_instances import active_dir, validate_configuration

        try:
            local_directory = active_dir()
            in_local_directory = p.parent.resolve() == local_directory.resolve()
        except (OSError, RuntimeError) as exc:
            raise RegistrarIndeterminateError(
                f"{p}: local instance directory could not be resolved: {exc}"
            ) from exc
        if not in_local_directory:
            raise RegistrarError(f"{p}: local instance envelope outside its user-local directory")
        declarations = validate_configuration(
            p.stem, data.get("configuration"), data.get("repo_root", "")
        )[1]
    else:
        declarations = expand_declaration_document(
            data, directory=p.parent, repo_root=repo_root,
            allow_plugin_companion=allow_plugin_companion,
        )
    source_path = str(p.absolute())
    return tuple(
        replace(declaration, source_path=declaration.source_path or source_path)
        for declaration in declarations
    )


def read_declaration_file(
    path: str | Path,
    *,
    allow_plugin_companion: bool = False,
    repo_root: str | Path | None = None,
) -> ProfileDeclaration:
    """Read a document that represents exactly one runtime declaration."""
    declarations = read_declaration_file_set(
        path, allow_plugin_companion=allow_plugin_companion, repo_root=repo_root
    )
    if len(declarations) != 1:
        raise RegistrarError(
            f"{path}: expands to {len(declarations)} declarations; "
            "read it through registrar discovery"
        )
    return declarations[0]


def _iter_declaration_files(
    location: Path, *, directory_reads: dict[Path, ReadStatus] | None = None,
) -> list[Path]:
    """Declaration documents directly under ``location`` (sorted, deterministic)."""
    if directory_reads is not None:
        directory_reads[location] = "error"
    try:
        root_info = location.lstat()
    except FileNotFoundError:
        if directory_reads is not None:
            directory_reads[location] = "missing"
        return []
    except OSError as exc:
        raise RegistrarIndeterminateError(
            f"{location}: declaration directory could not be inspected: {exc}"
        ) from exc
    if (
        not stat.S_ISDIR(root_info.st_mode)
        or stat.S_ISLNK(root_info.st_mode)
        or _is_reparse(root_info)
    ):
        raise RegistrarError(
            f"{location}: declaration location must be a regular non-reparse directory"
        )
    try:
        entries = sorted(location.iterdir(), key=lambda path: path.name)
    except OSError as exc:
        raise RegistrarIndeterminateError(
            f"{location}: declaration directory could not be enumerated: {exc}"
        ) from exc

    accepted: list[Path] = []
    status: ReadStatus = "complete"
    for entry in entries:
        if entry.suffix not in _DECL_SUFFIXES:
            continue
        try:
            info = entry.lstat()
        except FileNotFoundError:
            status = "error"
            continue
        except OSError as exc:
            raise RegistrarIndeterminateError(
                f"{entry}: declaration entry could not be inspected: {exc}"
            ) from exc
        if (
            stat.S_ISREG(info.st_mode)
            and not stat.S_ISLNK(info.st_mode)
            and not _is_reparse(info)
        ):
            accepted.append(entry)
    if directory_reads is not None:
        directory_reads[location] = status
    return accepted


def read_location(
    location: str | Path,
    *,
    owner: str | None = None,
    repo_root: str | Path | None = None,
    directory_reads: dict[Path, ReadStatus] | None = None,
    document_reads: DocumentReads | None = None,
) -> list[ProfileDeclaration]:
    """Read every declaration document directly under ``location``.

    Each declaration is stamped with ``owner`` provenance (when it does not carry its
    own). Missing/empty directories yield an empty list -- a pointer to a not-yet-synced
    repo is simply quiet, not an error. ``repo_root``, when known, is the repository
    these declarations belong to -- threaded through so a repository-issue-loop's
    named ``worker_identity`` resolves a repo-local override relative to that repo.
    """
    loc = Path(location).expanduser()
    out: list[ProfileDeclaration] = []
    for f in _iter_declaration_files(loc, directory_reads=directory_reads):
        for decl in read_declaration_file_set(f, repo_root=repo_root, document_reads=document_reads):
            out.append(decl.with_owner(owner) if owner else decl)
    return out


def read_repo_location_layers(
    repo_root: str | Path, *, owner: str | None = None,
    directory_reads: dict[Path, ReadStatus] | None = None,
    document_reads: DocumentReads | None = None,
) -> list[ProfileDeclaration]:
    """Read the effective declaration set for one repo root.

    Base declarations come from the canonical repo surface with legacy fallback.
    An explicit marketplace overlay directory may then replace or add
    declarations by logical name.
    """
    from .configuration_layers_adapter import configuration_report, read_registrar_layers

    report = configuration_report(Path(repo_root))
    if report is not None:
        return list(read_registrar_layers(
            report, owner=owner, directory_reads=directory_reads, document_reads=document_reads,
        ))
    merged: dict[str, ProfileDeclaration] = {}
    locations = (
        observed_repo_directories(Path(repo_root).expanduser())
        if directory_reads is not None
        else repo_config.layered_repo_surface_dirs(repo_root, "registrar")
    )
    for location in locations:
        layer: dict[str, ProfileDeclaration] = {}
        for declaration in read_location(
            location, owner=owner, repo_root=repo_root, directory_reads=directory_reads,
            document_reads=document_reads,
        ):
            if declaration.name in layer:
                raise RegistrarError(
                    f"duplicate profile name {declaration.name!r}: declared more than once "
                    f"under {location} -- names must be unique within one repo layer"
                )
            layer[declaration.name] = declaration
        merged.update(layer)
    return [merged[name] for name in sorted(merged)]


def discover_trusted(
    pointers: Iterable[Pointer] | None = None,
    *,
    base: Path | None = None,
    include_revision: bool = True,
) -> TrustedDiscovery:
    """Aggregate the declared profile set across all pointers.

    With no ``pointers`` the persisted registry is used. Declarations are returned
    sorted by name. A **duplicate profile name** across locations is a conflict (two
    sources claiming the same unit) and is rejected -- the registry is one source of
    truth, so the ambiguity must be resolved at declaration time.
    """
    return observe_trusted(pointers, base=base, include_revision=include_revision)


def discover(
    pointers: Iterable[Pointer] | None = None,
    *,
    base: Path | None = None,
) -> list[ProfileDeclaration]:
    """Compatibility wrapper returning trusted declarations only."""
    return list(discover_trusted(pointers, base=base)[1])


def discover_repo(repo_root: str | Path, *, owner: str | None = None) -> list[ProfileDeclaration]:
    """Convenience: read a single repo's in-repo declarations.

    The repo-sync discovery unit -- given a synced repo root, read what it declares
    without touching the persisted pointer registry.
    """
    root = Path(repo_root).expanduser()
    return read_repo_location_layers(
        root,
        owner=owner or f"repo:{root.name}",
    )


# -- Legacy env-profile back-compat bridge (Phase 4 migration) ----------------
#
# The migration off the unit-per-profile model is gradual: a host may still carry
# its old ``supervisor.env`` (primary) + ``supervisors/*.env`` profiles while the
# single ``supervise serve`` daemon takes over. This bridge lets the daemon run
# those legacy profiles *as declarations* (via
# :func:`agent_dispatch.registrar.declaration_from_env`) so switching the unit to
# ``supervise serve`` reproduces existing supervision losslessly -- no behavior
# change until an operator migrates each profile to a first-class declaration.

#: The install dir that holds the legacy supervisor env files (``~/.agent-dispatch``),
#: overridable for tests/alternate deployments.
INSTALL_DIR_ENV = "AGENT_DISPATCH_INSTALL_DIR"


def install_dir() -> Path:
    """The agent-dispatch install dir (holds ``supervisor.env`` + ``supervisors/``)."""
    return dispatch_install_dir()


def _parse_env_file(path: Path, *, strict: bool = False, content: bytes | None = None) -> dict[str, str]:
    """Parse a simple ``KEY=VALUE`` env file (``#`` comments + blanks skipped)."""
    out: dict[str, str] = {}
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            if strict:
                raise RegistrarError("legacy profile requires a regular file")
            return out
        errors = "strict" if strict else "replace"
        text = path.read_text(encoding="utf-8", errors=errors) if content is None else content.decode("utf-8", errors=errors)
    except OSError:
        if strict:
            raise
        return out
    for line in text.splitlines():
        s = line.strip()
        if strict and s and not s.startswith("#") and "=" not in s:
            raise RegistrarError("legacy profile contains an unsupported env line")
        if not s or s.startswith("#") or "=" not in s:
            continue
        key, value = s.split("=", 1)
        if strict and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key.strip()) is None:
            raise RegistrarError("legacy profile contains an unsupported assignment key")
        out[key.strip()] = value.strip()
    return out


def read_legacy_env_profiles(
    *,
    env_file: str | Path | None = None,
    profile_dir: str | Path | None = None,
    strict: bool = False,
) -> list[ProfileDeclaration]:
    """Read legacy ``AGENT_DISPATCH_SUPERVISE_*`` env profiles as declarations.

    Reads the primary ``env_file`` (default ``<install>/supervisor.env``) and every
    ``profile_dir/*.env`` (default ``<install>/supervisors/``), translating each into
    a :class:`ProfileDeclaration` via
    :func:`agent_dispatch.registrar.declaration_from_env`. The profile *name* is the
    file stem; provenance is stamped ``legacy-env:<name>`` when the profile does not
    carry its own owner.

    A profile with **no opt-in ``LABELS``** is skipped -- it is inert under the
    label-gated installer (a label-less supervisor would embody everything), so an
    empty default ``supervisor.env`` contributes nothing. A duplicate name (two env
    files sharing a stem) keeps the first read; the primary ``supervisor.env`` is read
    before the profile directory.
    Strict observation refuses unreadable, malformed or wrong-type inputs rather
    than qualifying the legacy reader's best-effort empty result.
    """
    from .registrar import declaration_from_env

    base = install_dir()
    primary = Path(env_file) if env_file is not None else base / "supervisor.env"
    profiles = Path(profile_dir) if profile_dir is not None else base / "supervisors"
    if strict:
        for path, expected in ((primary, stat.S_ISREG), (profiles, stat.S_ISDIR)):
            try:
                mode = path.stat().st_mode
            except FileNotFoundError:
                continue
            if not expected(mode):
                raise RegistrarError("legacy profile source has an unsupported file type")

    sources: list[tuple[str, Path]] = []
    if primary.is_file():
        sources.append((primary.stem, primary))
    if profiles.is_dir():
        paths = (f for f in profiles.iterdir() if f.match("*.env")) if strict else profiles.glob("*.env")
        sources.extend((f.stem, f) for f in sorted(paths))

    out: list[ProfileDeclaration] = []
    seen: set[str] = set()
    for name, path in sources:
        if name in seen:
            continue
        env = _parse_env_file(path, strict=strict)
        if not env.get("AGENT_DISPATCH_SUPERVISE_LABELS", "").strip():
            continue  # label-less -> inert; skip (matches the installer's gate)
        seen.add(name)
        decl = declaration_from_env(name, env)
        out.append(decl if decl.owner else decl.with_owner(f"legacy-env:{name}"))
    return out


def discover_with_legacy(
    *,
    base: Path | None = None,
    env_file: str | Path | None = None,
    profile_dir: str | Path | None = None,
) -> list[ProfileDeclaration]:
    """Pointer-discovered declarations plus the legacy env profiles, deduped by name.

    A first-class **declaration wins** over a legacy env profile of the same name, so
    migrating a profile to a declaration (and leaving the old ``*.env`` in place during
    transition) does not double-run it. Used by ``supervise serve --legacy-env``.
    """
    declared = discover(base=base)
    names = {d.name for d in declared}
    legacy = [
        d for d in read_legacy_env_profiles(env_file=env_file, profile_dir=profile_dir)
        if d.name not in names
    ]
    return [*declared, *legacy]


@dataclass(frozen=True)
class RegistrarDiscoveryReport:
    """Trusted-pointer and plugin-candidate state from one refresh."""

    trusted_authority: ScanAuthority
    trusted_error: str | None
    combined: CombinedRegistrarReport
    source_observations: tuple[RegistrarSourceObservation, ...] = ()


class RegistrarSources:
    """Stateful runtime view across trusted pointers and plugin candidates.

    Trusted pointer failures retain only the last trusted set. Plugin candidates
    continue scanning and reconciling independently, so a damaged ``pointers.json``
    cannot freeze a confirmed plugin disablement or deletion.
    """

    def __init__(
        self,
        *,
        base: Path | None = None,
        dropins: Path | None = None,
        activation_source: Callable[[], ActivationReport] | None = None,
        warning_tracker: WarningTracker | None = None,
        trusted_warning_tracker: WarningTracker | None = None,
    ):
        self.base = base
        self.dropins = dropins
        self.activation_source = activation_source
        self.warning_tracker = warning_tracker or WarningTracker()
        self.trusted_warning_tracker = (
            trusted_warning_tracker or WarningTracker(limit=1)
        )
        self._trusted: list[ProfileDeclaration] = []
        self._plugin_entries: dict[str, RegistrarCandidate] = {}
        self.last_report: RegistrarDiscoveryReport | None = None
        self._repo_root_cache: dict[str, tuple[Path, str, float]] = {}
        self._repo_root_cache_sig: tuple[int, int] | None = None

    def _pointers_stat_sig(self) -> tuple[int, int] | None:
        try:
            st = pointers_file(self.base).stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def _build_refresh_snapshot(self) -> RepositoryResourceSnapshot:
        sig = self._pointers_stat_sig()
        if sig != self._repo_root_cache_sig:
            self._repo_root_cache.clear()
            self._repo_root_cache_sig = sig
        now = time.monotonic()
        preloaded: dict[str, tuple[Path, str]] = {}
        expired: list[str] = []
        for name, (root, repo_class, expires_at) in self._repo_root_cache.items():
            if now < expires_at:
                preloaded[name] = (root, repo_class)
            else:
                expired.append(name)
        for name in expired:
            self._repo_root_cache.pop(name, None)
        return RepositoryResourceSnapshot(execution=False, preloaded_roots=preloaded)

    def _record_snapshot_roots(self, snapshot: RepositoryResourceSnapshot) -> None:
        now = time.monotonic()
        fresh_expires_at = now + 30.0
        for name, (root, repo_class) in snapshot.resolved_roots().items():
            existing = self._repo_root_cache.get(name)
            if (
                existing is not None
                and existing[0] == root
                and existing[1] == repo_class
                and now < existing[2]
            ):
                # Preserve original TTL for reused preloaded entries; never extend without a lookup.
                continue
            self._repo_root_cache[name] = (root, repo_class, fresh_expires_at)

    def configured_supervisor_cohort(self) -> ConfiguredSupervisorCohort:
        """Read configured membership, never infer it from discovered/enrolled pools."""
        return observe_configured_supervisors(pointers_file(self.base))

    def _trusted_error_finding(
        self,
        exc: Exception,
        *,
        reason: str,
    ) -> Finding:
        path = pointers_file(self.base)
        return Finding(
            registry="pointers.json",
            entry=str(path),
            status="indeterminate",
            reason=reason,
            remedy=(
                f"Run `agent-dispatch registrar doctor` and repair {path}; "
                "the runtime is retaining the last trusted declaration set."
            ),
            detail=str(exc),
        )

    @staticmethod
    def _emit_batch(batch: Any, *, doctor: str) -> None:
        for finding in batch.emitted:
            target = f" -> {finding.target}" if finding.target else ""
            detail = f": {finding.detail}" if finding.detail else ""
            log.warning(
                "%s: %s: %s%s%s; run `%s`",
                finding.registry,
                finding.reason,
                finding.entry,
                target,
                detail,
                doctor,
            )
        if batch.suppressed:
            log.warning(
                "%s additional registrar finding(s) suppressed; run `%s`",
                batch.suppressed,
                doctor,
            )
        if batch.recovered:
            log.info(
                "%s registrar entry finding(s) recovered; current state is active again",
                batch.recovered,
            )

    def refresh(
        self, *, emit_warnings: bool = True, include_revision: bool = True,
    ) -> RegistrarDiscoveryReport:
        """Refresh both tiers while retaining uncertainty only within its tier."""
        from .registrar_registry import (
            combine_registrar_sources,
            scan_registrar_registry,
        )

        trusted_authority = ScanAuthority.COMPLETE
        trusted_error: str | None = None
        trusted_findings: list[Finding] = []
        source_observations: tuple[RegistrarSourceObservation, ...] = ()
        snapshot = self._build_refresh_snapshot()
        with active_repository_resource_snapshot(snapshot):
            try:
                discovery = (
                    discover_trusted(base=self.base)
                    if include_revision
                    else discover_trusted(base=self.base, include_revision=False)
                )
                trusted_authority, trusted = discovery
                source_observations = getattr(discovery, "source_observations", ())
            except RegistrarIndeterminateError as exc:
                trusted = self._trusted
                trusted_authority = ScanAuthority.INDETERMINATE
                trusted_error = str(exc)
                trusted_findings.append(
                    self._trusted_error_finding(exc, reason="registry-indeterminate")
                )
            except RegistrarError as exc:
                trusted = self._trusted
                trusted_authority = ScanAuthority.INDETERMINATE
                trusted_error = str(exc)
                reason = "invalid-entry"
                if isinstance(exc, RegistrarObservationError):
                    source_observations = exc.source_observations
                    if exc.indeterminate:
                        reason = "registry-indeterminate"
                trusted_findings.append(
                    self._trusted_error_finding(exc, reason=reason)
                )
            else:
                self._trusted = list(trusted)

            plugins = scan_registrar_registry(
                self.dropins,
                previous=self._plugin_entries,
                activation_source=self.activation_source,
            )
        self._record_snapshot_roots(snapshot)
        self._plugin_entries = dict(plugins.entries)
        combined = combine_registrar_sources(trusted, plugins)
        report = RegistrarDiscoveryReport(
            trusted_authority=trusted_authority,
            trusted_error=trusted_error,
            combined=combined,
            source_observations=source_observations,
        )
        self.last_report = report

        if emit_warnings:
            self._emit_batch(
                self.trusted_warning_tracker.select(trusted_findings),
                doctor="agent-dispatch registrar doctor",
            )
            self._emit_batch(
                self.warning_tracker.select(combined.findings),
                doctor="agent-dispatch registrar doctor",
            )
        return report

    def discover(self) -> list[ProfileDeclaration]:
        """Return the reconciled trusted-plus-plugin declaration set."""
        report = self.refresh()
        return list(report.combined.declarations)

    def discover_with_legacy(
        self,
        *,
        env_file: str | Path | None = None,
        profile_dir: str | Path | None = None,
    ) -> list[ProfileDeclaration]:
        """Return current declarations plus non-conflicting legacy env profiles."""
        declared = self.discover()
        names = {declaration.name for declaration in declared}
        legacy = [
            declaration
            for declaration in read_legacy_env_profiles(
                env_file=env_file,
                profile_dir=profile_dir,
            )
            if declaration.name not in names
        ]
        return [*declared, *legacy]
