"""Dual-layout runtime source resolver and authoritative replacement controller.

Resolves a domain's runtime source across both new ``apps/<domain>/`` (preferred
when present) and legacy ``plugins/<name>/`` layouts — or directly from a
self-contained prepared package directory with zero sibling repo checkout — and
applies the authoritative runtime replacement contract from
``visions/installer/README.md#authoritative-runtime-replacement``:

* Key slots by admitted source identity ``(version, layout, source_digest)``
  under ``<runtime_root>/versions/<slot_id>/``; never reuse a slot whose
  receipt differs from the admitted identity.
* Stage into an OS-locked ``<runtime_root>/staging/<stage_id>/`` directory,
  build a real isolated runtime environment with a runnable entrypoint
  executable, and run mandatory import + entrypoint readiness probes before
  publication (never ``uv run`` deferral).
* Establish stable ``PATH`` shims BEFORE committing the single atomic selection
  file (``<runtime_root>/current-selection``) via write-temp + fsync +
  ``os.replace`` so a shim write or selection commit failure never mutates the
  active runtime.
* Coordinate staging commit, selection, lease acquisition, rollback, and
  pruning under a shared ``OperationLock``; participate in keeper-lease
  protection from generated runtime shims; protect active staging directories,
  current slot, rollback anchor slot, and live-leased slots during pruning.
* Reject POSIX symlinks and Windows junctions/reparse points fail-closed across
  source resolution, tree copies, slot reuse, leases, and prune roots.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from single_instance_lease import OperationLock

from ._dual_layout_fs import (
    DEFAULT_IGNORE_DIRS,
    DEFAULT_IGNORE_SUFFIXES,
    acquire_stage_lock,
    assert_tree_has_no_links,
    check_ordinary_path,
    close_slot_lease as _close_slot_lease,
    copy_ordinary_tree,
    hash_ordinary_tree,
    hash_source_closure,
    is_link_or_reparse_point,
    live_leased_slots as _fs_live_leased_slots,
    open_slot_lease_locked as _fs_open_slot_lease_locked,
    release_trash_batch_lock,
    remove_ordinary_tree,
    replace_dir_atomic,
    restore_files as _restore_launcher_targets,
    runtime_lifecycle_lock,
    runtime_operation_lock,
    snapshot_files as _snapshot_files,
    stage_lock_is_active,
    try_acquire_trash_batch_lock,
    write_atomic,
)
from ._dual_layout_runtime import (
    BuiltRuntime,
    LAUNCHER_SCRIPT,
    LEASES_DIR,
    PlatformKind,
    SELECTION_MARKER,
    admit_binstub_targets,
    build_slot_runtime,
    collect_local_dependency_closure,
    host_platform as _host_platform,
    is_attributable_binstub,
    load_versioned_runtime,
    protected_versioned_runtime_slots,
    read_package_metadata as _read_package_metadata,
    render_domain_binstubs,
    render_stable_launcher,
    stage_local_dependencies,
    validate_slot_id as _validate_slot_id,
    verify_legacy_slot_readiness,
    verify_slot_readiness,
)
from ._dual_layout_slots import (
    COMPLETE_MARKER,
    CURRENT_MARKER,
    ROLLBACK_MARKER,
    SLOT_RECEIPT_SCHEMA as _SLOT_RECEIPT_SCHEMA,
    SelectionState,
    commit_selection as _commit_selection,
    is_legacy_receipt as _is_legacy_receipt,
    read_incumbent_selection,
    read_selection,
    read_slot_receipt,
    slot_is_complete,
    slot_matches_source,
)

__all__ = [
    "BuiltRuntime",
    "COMPLETE_MARKER",
    "CURRENT_MARKER",
    "CleanupResult",
    "DualLayoutSource",
    "LAUNCHER_SCRIPT",
    "LEASES_DIR",
    "LayoutKind",
    "PlatformKind",
    "ROLLBACK_MARKER",
    "ReplacementResult",
    "RollbackResult",
    "SELECTION_MARKER",
    "STAGING_DIR",
    "SelectionState",
    "acquire_slot_lease",
    "admit_binstub_targets",
    "assert_tree_has_no_links",
    "build_slot_runtime",
    "check_ordinary_path",
    "command_name_for_domain",
    "hash_ordinary_tree",
    "is_attributable_binstub",
    "is_link_or_reparse_point",
    "legacy_plugin_name",
    "make_slot_id",
    "normalize_domain_id",
    "prune_retired_slots",
    "read_selection",
    "read_slot_receipt",
    "render_domain_binstubs",
    "repair_domain_binstubs",
    "replace_domain_runtime",
    "resolve_domain_source",
    "resolve_install_entrypoint",
    "rollback_domain_runtime",
    "runtime_lifecycle_lock",
    "runtime_operation_lock",
    "slot_is_complete",
    "slot_matches_source",
    "verify_slot_readiness",
]

LayoutKind = Literal["app", "plugin", "service", "standalone"]

_DOMAIN_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_SLOT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")
_SERVICE_DOMAIN_ALIASES: dict[str, str] = {"pr": "pull-requests"}
_NON_AGENT_DOMAINS: frozenset[str] = frozenset({
    "budget-guidance",
    "context-handoff",
    "customizing-copilot",
    "efforts",
    "harness-knowledge",
    "visions",
    "wsl-setup",
})

STAGING_DIR = "staging"
_TRASH_DIR = ".cleanup-trash"


@dataclass(frozen=True)
class DualLayoutSource:
    """Resolved runtime package source under dual layout."""

    domain: str
    layout: LayoutKind
    path: Path
    pyproject: Path
    package_name: str
    version: str
    install_script: Path | None
    source_digest: str
    source_root: Path | None = None
    local_dependencies: tuple[tuple[str, Path], ...] = ()


@dataclass(frozen=True)
class ReplacementResult:
    """Outcome of an authoritative dual-layout install, update, or repair."""

    domain: str
    version: str
    layout: LayoutKind
    slot_id: str
    source_digest: str
    slot: Path
    previous_slot: str | None
    binstubs: tuple[Path, ...]
    predecessor_retired: bool
    predecessor_warning: str | None = None


@dataclass(frozen=True)
class RollbackResult:
    """Outcome of rolling back to a prior complete generation (possibly another layout)."""

    domain: str
    restored_slot: str
    restored_version: str
    restored_layout: str
    previous_slot: str | None
    slot: Path
    binstubs: tuple[Path, ...]


@dataclass(frozen=True)
class CleanupResult:
    """Outcome of protected slot and staging pruning."""

    removed: tuple[str, ...]
    retained: tuple[str, ...]


RuntimeBuilder = Callable[[Path, DualLayoutSource, str, PlatformKind], BuiltRuntime]


def normalize_domain_id(identifier: str) -> str:
    """Normalize a domain, plugin, or service alias to its canonical domain ID."""
    if not isinstance(identifier, str) or not _DOMAIN_RE.fullmatch(identifier):
        raise ValueError(f"Invalid domain identifier: {identifier!r}")
    bare = identifier.removeprefix("agent-")
    return _SERVICE_DOMAIN_ALIASES.get(bare, bare)


def legacy_plugin_name(identifier: str) -> str:
    """Return the legacy ``plugins/<name>`` directory name for ``identifier``."""
    domain = normalize_domain_id(identifier)
    if identifier.startswith("agent-"):
        return f"agent-{domain}"
    if domain in _NON_AGENT_DOMAINS:
        return domain
    return f"agent-{domain}"


def command_name_for_domain(identifier: str) -> str:
    """Return the published CLI command name preserved across layout migration."""
    return legacy_plugin_name(identifier)


def make_slot_id(version: str, layout: LayoutKind, source_digest: str) -> str:
    """Derive a collision-free slot ID keyed by ``(version, layout, source_digest)``."""
    _validate_slot_id(version)
    if not re.fullmatch(r"[0-9a-f]{12,64}", source_digest):
        raise ValueError(f"Invalid source digest: {source_digest!r}")
    return _validate_slot_id(f"{version}-{layout}-{source_digest[:12]}")


def _find_entrypoint(directory: Path, *, platform_name: PlatformKind | None = None) -> Path | None:
    plat = _host_platform() if platform_name is None else platform_name
    ext = "ps1" if plat == "win32" else "sh"
    for rel in (
        Path("bin") / f"setup.{ext}",
        Path("scripts") / f"install.{ext}",
        Path(f"bootstrap.{ext}"),
    ):
        candidate = directory / rel
        if not candidate.exists() and not is_link_or_reparse_point(candidate):
            continue
        check_ordinary_path(candidate, root=directory)
        if candidate.is_file():
            return candidate
    return None


def resolve_domain_source(
    source_root: Path,
    identifier: str,
    *,
    include_services: bool = False,
    prefer_layout: Literal["app", "plugin"] | None = None,
    platform_name: PlatformKind | None = None,
) -> DualLayoutSource | None:
    """Resolve a domain's runtime source under ``source_root`` with zero sibling-repo assumption."""
    check_ordinary_path(source_root)
    domain = normalize_domain_id(identifier)
    legacy = legacy_plugin_name(identifier)

    app_candidates: list[tuple[LayoutKind, Path]] = [("app", source_root / "apps" / domain)]
    if identifier != domain:
        app_candidates.append(("app", source_root / "apps" / identifier))

    plugin_candidates: list[tuple[LayoutKind, Path]] = [("plugin", source_root / "plugins" / legacy)]
    if identifier != legacy:
        plugin_candidates.append(("plugin", source_root / "plugins" / identifier))

    service_candidates: list[tuple[LayoutKind, Path]] = []
    if include_services:
        service_candidates.append(("service", source_root / "services" / domain))
        for alias, target in _SERVICE_DOMAIN_ALIASES.items():
            if target == domain:
                service_candidates.append(("service", source_root / "services" / alias))

    ordered: list[tuple[LayoutKind, Path]] = (
        [*plugin_candidates, *app_candidates, *service_candidates]
        if prefer_layout == "plugin"
        else [*app_candidates, *plugin_candidates, *service_candidates]
    )
    ordered.append(("standalone", source_root))

    seen: set[Path] = set()
    for layout, candidate in ordered:
        if candidate in seen:
            continue
        seen.add(candidate)
        if not candidate.exists() and not is_link_or_reparse_point(candidate):
            continue
        check_ordinary_path(candidate, root=source_root)
        if not candidate.is_dir():
            continue
        manifest = candidate / "pyproject.toml"
        if not manifest.exists() and not is_link_or_reparse_point(manifest):
            continue
        check_ordinary_path(manifest, root=source_root)
        if manifest.is_file():
            pkg_name, version, _ = _read_package_metadata(manifest)
            local_deps = collect_local_dependency_closure(candidate, boundary=source_root)
            digest = hash_source_closure(
                candidate,
                local_deps,
                ignore_dir_names=DEFAULT_IGNORE_DIRS,
                ignore_suffixes=DEFAULT_IGNORE_SUFFIXES,
            )
            return DualLayoutSource(
                domain=domain,
                layout=layout,
                path=candidate,
                pyproject=manifest,
                package_name=pkg_name,
                version=version,
                install_script=_find_entrypoint(candidate, platform_name=platform_name),
                source_digest=digest,
                source_root=source_root,
                local_dependencies=local_deps,
            )
    return None


def resolve_install_entrypoint(
    source_root: Path,
    identifier: str,
    *,
    platform_name: PlatformKind | None = None,
) -> Path | None:
    """Resolve the explicit setup/update entrypoint for ``identifier`` under dual layout."""
    check_ordinary_path(source_root)
    domain = normalize_domain_id(identifier)
    legacy = legacy_plugin_name(identifier)
    plat = _host_platform() if platform_name is None else platform_name
    ext = "ps1" if plat == "win32" else "sh"

    candidates = [
        source_root / "apps" / domain / "bin" / f"setup.{ext}",
        source_root / "apps" / domain / "scripts" / f"install.{ext}",
        source_root / "install" / domain / f"bootstrap.{ext}",
        source_root / "plugins" / legacy / "scripts" / f"install.{ext}",
        source_root / "services" / domain / f"bootstrap.{ext}",
    ]
    for alias, target in _SERVICE_DOMAIN_ALIASES.items():
        if target == domain:
            candidates.append(source_root / "services" / alias / f"bootstrap.{ext}")
            candidates.append(source_root / "install" / alias / f"bootstrap.{ext}")
    candidates.extend([
        source_root / "bin" / f"setup.{ext}",
        source_root / "scripts" / f"install.{ext}",
        source_root / f"bootstrap.{ext}",
    ])
    for candidate in candidates:
        if not candidate.exists() and not is_link_or_reparse_point(candidate):
            continue
        check_ordinary_path(candidate, root=source_root)
        if candidate.is_file():
            return candidate
    return None


def _write_binstubs(
    command: str,
    runtime_root: Path,
    bin_dir: Path,
    *,
    platform_name: PlatformKind | None = None,
) -> tuple[Path, ...]:
    admit_binstub_targets(command, runtime_root, bin_dir, platform_name=platform_name)
    launcher_path = runtime_root / LAUNCHER_SCRIPT
    write_atomic(launcher_path, render_stable_launcher(command).encode("utf-8"))
    written: list[Path] = []
    for name, body in render_domain_binstubs(command, runtime_root, platform_name=platform_name).items():
        target = bin_dir / name
        write_atomic(target, body.encode("utf-8"), executable=(not name.endswith((".cmd", ".ps1"))))
        written.append(target)
    return tuple(written)


def _publish_binstubs_and_selection(
    command: str,
    runtime_root: Path,
    bin_dir: Path,
    *,
    slot_id: str,
    rollback_slot: str | None,
    platform_name: PlatformKind,
) -> tuple[Path, ...]:
    """Establish shims and commit selection markers; restore overwritten targets on failure."""
    admit_binstub_targets(command, runtime_root, bin_dir, platform_name=platform_name)
    targets = [
        runtime_root / LAUNCHER_SCRIPT,
        *(bin_dir / name for name in render_domain_binstubs(command, runtime_root, platform_name=platform_name)),
        runtime_root / SELECTION_MARKER,
        runtime_root / CURRENT_MARKER,
        runtime_root / ROLLBACK_MARKER,
    ]
    snapshot = _snapshot_files(targets)
    try:
        binstubs = _write_binstubs(command, runtime_root, bin_dir, platform_name=platform_name)
        _commit_selection(runtime_root, slot_id, rollback_slot)
        return binstubs
    except BaseException:
        _restore_launcher_targets(snapshot)
        raise


def repair_domain_binstubs(
    command: str,
    runtime_root: Path,
    bin_dir: Path,
    *,
    platform_name: PlatformKind | None = None,
) -> tuple[Path, ...]:
    """Write or repair ``PATH`` binstubs and reconcile selection markers under shared lock."""
    plat = _host_platform() if platform_name is None else platform_name
    with runtime_operation_lock(runtime_root):
        selection = read_selection(runtime_root)
        if selection.current_slot is None or not slot_is_complete(runtime_root, selection.current_slot):
            raise RuntimeError(f"Cannot repair binstubs for {command}: no complete active generation")
        return _publish_binstubs_and_selection(
            command, runtime_root, bin_dir,
            slot_id=selection.current_slot, rollback_slot=selection.rollback_slot, platform_name=plat,
        )


def _open_slot_lease_locked(runtime_root: Path, slot_id: str) -> tuple[OperationLock, Path]:
    _validate_slot_id(slot_id)
    if not slot_is_complete(runtime_root, slot_id):
        raise RuntimeError(f"Cannot lease incomplete or absent slot: {slot_id}")
    return _fs_open_slot_lease_locked(runtime_root, slot_id, leases_dir_name=LEASES_DIR)


@contextmanager
def acquire_slot_lease(runtime_root: Path, slot_id: str) -> Iterator[Path]:
    """Acquire an OS-locked keeper lease on ``slot_id`` coordinated with pruning."""
    _validate_slot_id(slot_id)
    with runtime_operation_lock(runtime_root):
        lock, lease_path = _open_slot_lease_locked(runtime_root, slot_id)
    try:
        yield lease_path
    finally:
        _close_slot_lease(lock, lease_path)


def _built_from_receipt(receipt: dict[str, Any]) -> BuiltRuntime:
    return BuiltRuntime(
        python_relpath=str(receipt["python_relpath"]),
        entrypoint_relpath=str(receipt["entrypoint_relpath"]),
        runner_relpath=str(receipt["runner_relpath"]),
        import_name=str(receipt["import_name"]),
    )


def _find_reusable_slot(
    runtime_root: Path, base_slot_id: str, source: DualLayoutSource,
) -> str | None:
    """Find an existing complete slot matching ``source`` (preferring the active generation)."""
    selection = read_incumbent_selection(runtime_root)
    candidates: list[str] = []
    if selection.current_slot is not None and (
        selection.current_slot == base_slot_id
        or selection.current_slot.startswith(f"{base_slot_id}-g")
    ):
        candidates.append(selection.current_slot)
    if base_slot_id not in candidates:
        candidates.append(base_slot_id)
    versions_dir = runtime_root / "versions"
    if versions_dir.is_dir() and not is_link_or_reparse_point(versions_dir):
        for entry in sorted(versions_dir.iterdir()):
            if (
                entry.name.startswith(f"{base_slot_id}-g")
                and entry.name not in candidates
                and _SLOT_ID_RE.fullmatch(entry.name)
            ):
                candidates.append(entry.name)
    for cand in candidates:
        if slot_matches_source(runtime_root, cand, source):
            return cand
    return None


def _allocate_fresh_slot_id(versions_dir: Path, base_slot_id: str) -> str:
    """Allocate a fresh non-colliding slot ID without ever displacing an existing slot directory."""
    base_path = versions_dir / base_slot_id
    if not base_path.exists() and not is_link_or_reparse_point(base_path):
        return base_slot_id
    while True:
        candidate = _validate_slot_id(f"{base_slot_id}-g{uuid.uuid4().hex[:8]}")
        cand_path = versions_dir / candidate
        if not cand_path.exists() and not is_link_or_reparse_point(cand_path):
            return candidate


def _select_next_rollback(
    runtime_root: Path, selection: SelectionState, next_slot_id: str,
) -> str | None:
    """Capture the incumbent slot as rollback anchor when complete (dual-layout or legacy)."""
    previous = selection.current_slot
    if previous is not None and previous != next_slot_id and slot_is_complete(runtime_root, previous):
        return previous
    return selection.rollback_slot


def replace_domain_runtime(
    source_root: Path,
    identifier: str,
    runtime_root: Path,
    bin_dir: Path,
    *,
    platform_name: PlatformKind | None = None,
    prefer_layout: Literal["app", "plugin"] | None = None,
    runtime_builder: RuntimeBuilder | None = None,
    readiness_check: Callable[[Path], None] | None = None,
    retire_predecessor: Callable[[str], None] | None = None,
) -> ReplacementResult:
    """Stage, build, probe, establish shims, and atomically publish a domain runtime."""
    plat = _host_platform() if platform_name is None else platform_name
    check_ordinary_path(runtime_root)
    check_ordinary_path(bin_dir)
    resolved = resolve_domain_source(
        source_root, identifier, prefer_layout=prefer_layout, platform_name=plat,
    )
    if resolved is None:
        raise FileNotFoundError(
            f"No dual-layout runtime source found for {identifier!r} under {source_root}"
        )
    command = command_name_for_domain(resolved.domain)
    admit_binstub_targets(command, runtime_root, bin_dir, platform_name=plat)
    base_slot_id = make_slot_id(resolved.version, resolved.layout, resolved.source_digest)
    versions_dir = runtime_root / "versions"
    staging_root = runtime_root / STAGING_DIR
    builder = build_slot_runtime if runtime_builder is None else runtime_builder

    reuse_slot_id: str | None = None
    reuse_receipt: dict[str, Any] | None = None
    reuse_lease: tuple[OperationLock, Path] | None = None
    with runtime_operation_lock(runtime_root):
        check_ordinary_path(versions_dir, root=runtime_root)
        check_ordinary_path(staging_root, root=runtime_root)
        versions_dir.mkdir(parents=True, exist_ok=True)
        staging_root.mkdir(parents=True, exist_ok=True)
        candidate_id = _find_reusable_slot(runtime_root, base_slot_id, resolved)
        if candidate_id is not None:
            reuse_receipt = read_slot_receipt(versions_dir / candidate_id)
            if reuse_receipt is not None:
                reuse_lease = _open_slot_lease_locked(runtime_root, candidate_id)
                reuse_slot_id = candidate_id

    published = False
    slot_id = base_slot_id
    slot = versions_dir / slot_id
    previous: str | None = None
    binstubs: tuple[Path, ...] = ()

    if reuse_slot_id is not None and reuse_receipt is not None and reuse_lease is not None:
        reuse_lock, reuse_lease_path = reuse_lease
        try:
            with runtime_lifecycle_lock(runtime_root):
                reuse_ready = False
                try:
                    verify_slot_readiness(
                        versions_dir / reuse_slot_id,
                        built=_built_from_receipt(reuse_receipt),
                        platform_name=plat,
                        extra_probe=readiness_check,
                    )
                    reuse_ready = True
                except Exception:
                    # Failed reuse qualification is a cache miss; stage a fresh repair generation.
                    reuse_ready = False
                if reuse_ready:
                    with runtime_operation_lock(runtime_root):
                        if slot_matches_source(runtime_root, reuse_slot_id, resolved):
                            selection = read_incumbent_selection(runtime_root)
                            previous = selection.current_slot
                            next_rollback = _select_next_rollback(runtime_root, selection, reuse_slot_id)
                            binstubs = _publish_binstubs_and_selection(
                                command, runtime_root, bin_dir,
                                slot_id=reuse_slot_id, rollback_slot=next_rollback, platform_name=plat,
                            )
                            slot_id = reuse_slot_id
                            slot = versions_dir / slot_id
                            published = True
        finally:
            _close_slot_lease(reuse_lock, reuse_lease_path)

    if not published:
        stage_name = f"stage-{base_slot_id}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        staging = staging_root / stage_name
        with runtime_operation_lock(runtime_root):
            check_ordinary_path(staging_root, root=runtime_root)
            staging_root.mkdir(parents=True, exist_ok=True)
            stage_lock_path = staging_root.resolve() / f"{stage_name}.lock"
            stage_lock = acquire_stage_lock(staging_root, stage_name)
        try:
            copy_ordinary_tree(resolved.path, staging)
            staged_deps = stage_local_dependencies(staging, resolved.local_dependencies)
            staged_digest = hash_source_closure(
                staging,
                staged_deps,
                ignore_dir_names=DEFAULT_IGNORE_DIRS | {".local-deps"},
                ignore_suffixes=DEFAULT_IGNORE_SUFFIXES,
            )
            if staged_digest != resolved.source_digest:
                raise RuntimeError(
                    f"Staged source drifted from admitted digest for {resolved.domain}: "
                    f"expected {resolved.source_digest[:12]}, got {staged_digest[:12]}"
                )
            if staged_deps:
                primary_rel = (
                    resolved.path.resolve().relative_to(source_root.resolve()).as_posix()
                    if resolved.path.resolve() != source_root.resolve()
                    else "."
                )
                closure_doc = {
                    "primary_rel": primary_rel,
                    "entries": [
                        {"rel": rel_key, "staged": staged_path.relative_to(staging).as_posix()}
                        for rel_key, staged_path in staged_deps
                    ],
                }
                write_atomic(
                    staging / ".local-deps" / ".closure.json",
                    (json.dumps(closure_doc, indent=2, sort_keys=True) + "\n").encode("utf-8"),
                )
            built = builder(staging, resolved, command, plat)
            verify_slot_readiness(staging, built=built, platform_name=plat, extra_probe=readiness_check)
            with runtime_operation_lock(runtime_root):
                admit_binstub_targets(command, runtime_root, bin_dir, platform_name=plat)
                slot_id = _allocate_fresh_slot_id(versions_dir, base_slot_id)
                slot = versions_dir / slot_id
                check_ordinary_path(slot, root=runtime_root)
                receipt = {
                    "schema": _SLOT_RECEIPT_SCHEMA,
                    "version": 2,
                    "slot_id": slot_id,
                    "domain": resolved.domain,
                    "layout": resolved.layout,
                    "package_name": resolved.package_name,
                    "runtime_version": resolved.version,
                    "source_digest": resolved.source_digest,
                    "python_relpath": built.python_relpath,
                    "entrypoint_relpath": built.entrypoint_relpath,
                    "runner_relpath": built.runner_relpath,
                    "import_name": built.import_name,
                    "source_relpath": resolved.path.relative_to(source_root).as_posix()
                    if resolved.path != source_root else ".",
                }
                write_atomic(
                    staging / COMPLETE_MARKER,
                    (json.dumps(receipt, indent=2, sort_keys=True) + "\n").encode("utf-8"),
                )
                replace_dir_atomic(staging, slot)
                selection = read_incumbent_selection(runtime_root)
                previous = selection.current_slot
                next_rollback = _select_next_rollback(runtime_root, selection, slot_id)
                binstubs = _publish_binstubs_and_selection(
                    command, runtime_root, bin_dir,
                    slot_id=slot_id, rollback_slot=next_rollback, platform_name=plat,
                )
        except BaseException:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            raise
        finally:
            stage_lock.release()
            stage_lock_path.unlink(missing_ok=True)

    predecessor_retired = True
    predecessor_warning: str | None = None
    if previous is not None and previous != slot_id and retire_predecessor is not None:
        try:
            with runtime_lifecycle_lock(runtime_root):
                with runtime_operation_lock(runtime_root):
                    current_now = read_incumbent_selection(runtime_root).current_slot
                if current_now == previous:
                    predecessor_retired = False
                    predecessor_warning = (
                        f"Predecessor {previous} retirement skipped: generation is active again"
                    )
                else:
                    retire_predecessor(previous)
        except Exception as exc:  # best-effort retirement never fails an active incoming slot
            predecessor_retired = False
            predecessor_warning = f"Predecessor {previous} retirement deferred: {exc}"

    return ReplacementResult(
        domain=resolved.domain,
        version=resolved.version,
        layout=resolved.layout,
        slot_id=slot_id,
        source_digest=resolved.source_digest,
        slot=slot,
        previous_slot=previous,
        binstubs=binstubs,
        predecessor_retired=predecessor_retired,
        predecessor_warning=predecessor_warning,
    )


def rollback_domain_runtime(
    identifier: str,
    runtime_root: Path,
    bin_dir: Path,
    *,
    target_slot: str | None = None,
    platform_name: PlatformKind | None = None,
    readiness_check: Callable[[Path], None] | None = None,
) -> RollbackResult:
    """Protect candidate with a keeper lease, probe outside lock, revalidate, then commit rollback."""
    plat = _host_platform() if platform_name is None else platform_name
    check_ordinary_path(runtime_root)
    check_ordinary_path(bin_dir)
    domain = normalize_domain_id(identifier)
    command = command_name_for_domain(domain)

    with runtime_lifecycle_lock(runtime_root):
        with runtime_operation_lock(runtime_root):
            selection = read_selection(runtime_root)
            expected_current = selection.current_slot
            candidate = (
                _validate_slot_id(target_slot)
                if target_slot is not None
                else selection.rollback_slot
            )
            if candidate is None or not slot_is_complete(runtime_root, candidate):
                raise RuntimeError(f"No complete rollback generation available for {domain}")
            slot = runtime_root / "versions" / candidate
            receipt = read_slot_receipt(slot)
            if receipt is None:
                raise RuntimeError(f"Rollback slot receipt is unavailable: {candidate}")
            lease_lock, lease_path = _open_slot_lease_locked(runtime_root, candidate)

        try:
            if _is_legacy_receipt(receipt):
                verify_legacy_slot_readiness(
                    slot,
                    command=command,
                    platform_name=plat,
                    extra_probe=readiness_check,
                )
            else:
                verify_slot_readiness(
                    slot,
                    built=_built_from_receipt(receipt),
                    platform_name=plat,
                    extra_probe=readiness_check,
                )
            with runtime_operation_lock(runtime_root):
                latest_selection = read_selection(runtime_root)
                if latest_selection.current_slot != expected_current:
                    raise RuntimeError(
                        f"Active selection changed during rollback verification: "
                        f"expected {expected_current!r}, found {latest_selection.current_slot!r}"
                    )
                if target_slot is None and latest_selection.rollback_slot != candidate:
                    raise RuntimeError(
                        f"Rollback target changed during rollback verification: "
                        f"expected {candidate!r}, found {latest_selection.rollback_slot!r}"
                    )
                if not slot_is_complete(runtime_root, candidate):
                    raise RuntimeError(f"Rollback candidate is no longer complete: {candidate}")
                is_legacy = _is_legacy_receipt(receipt)
                restored_layout = "legacy" if is_legacy else str(receipt.get("layout", "unknown"))
                restored_version = str(
                    receipt.get("version", candidate)
                    if is_legacy
                    else receipt.get("runtime_version", candidate)
                )
                next_rollback = _select_next_rollback(runtime_root, latest_selection, candidate)
                binstubs = _publish_binstubs_and_selection(
                    command, runtime_root, bin_dir,
                    slot_id=candidate, rollback_slot=next_rollback, platform_name=plat,
                )
                return RollbackResult(
                    domain=domain,
                    restored_slot=candidate,
                    restored_version=restored_version,
                    restored_layout=restored_layout,
                    previous_slot=expected_current,
                    slot=slot,
                    binstubs=binstubs,
                )
        finally:
            _close_slot_lease(lease_lock, lease_path)


def prune_retired_slots(runtime_root: Path) -> CleanupResult:
    """Detach unprotected slots/staging under a short lock, then delete them outside the lock."""
    check_ordinary_path(runtime_root)
    trash_root = runtime_root / _TRASH_DIR
    retained: list[str] = []
    detached_targets: list[tuple[str, Path]] = []
    batch_dir: Path | None = None
    stale_batches: list[Path] = []
    vr = load_versioned_runtime()

    with ExitStack() as lock_stack:
        def _ensure_batch_dir() -> Path:
            nonlocal batch_dir
            if batch_dir is not None:
                return batch_dir
            batch_name = f"batch-{os.getpid()}-{uuid.uuid4().hex[:8]}"
            acquired = try_acquire_trash_batch_lock(trash_root, batch_name)
            if acquired is None:
                raise RuntimeError(f"Failed to acquire cleanup batch lock: {batch_name}")
            b_lock, b_lock_path = acquired
            candidate_dir = trash_root / batch_name
            lock_stack.callback(release_trash_batch_lock, b_lock, b_lock_path, candidate_dir)
            candidate_dir.mkdir(parents=True, exist_ok=False)
            batch_dir = candidate_dir
            return batch_dir

        with runtime_operation_lock(runtime_root):
            versions_dir = runtime_root / "versions"
            staging_root = runtime_root / STAGING_DIR
            for root_dir in (versions_dir, staging_root, trash_root):
                if root_dir.exists() or is_link_or_reparse_point(root_dir):
                    check_ordinary_path(root_dir, root=runtime_root)
                    if not root_dir.is_dir():
                        raise ValueError(f"Prune root is not an ordinary directory: {root_dir}")

            protected = _fs_live_leased_slots(runtime_root, leases_dir_name=LEASES_DIR)
            selection = read_selection(runtime_root)
            if selection.current_slot is not None:
                protected.add(selection.current_slot)
            if selection.rollback_slot is not None:
                protected.add(selection.rollback_slot)
            protected_lower = {slot.lower() for slot in protected} | protected_versioned_runtime_slots(
                runtime_root, vr=vr,
            )

            detach_idx = 0
            if versions_dir.is_dir():
                for entry in sorted(versions_dir.iterdir()):
                    check_ordinary_path(entry, root=versions_dir)
                    if not entry.is_dir():
                        continue
                    if (
                        entry.name in protected
                        or entry.name.lower() in protected_lower
                        or not _SLOT_ID_RE.fullmatch(entry.name)
                        or entry.name.endswith(".")
                    ):
                        retained.append(entry.name)
                        continue
                    with vr._cleanup_lease(runtime_root, entry.name) as admitted:
                        if not admitted:
                            retained.append(entry.name)
                            continue
                        live_sel = read_selection(runtime_root)
                        live_protected = protected_versioned_runtime_slots(runtime_root, vr=vr)
                        if live_sel.current_slot is not None:
                            live_protected.add(live_sel.current_slot.lower())
                        if live_sel.rollback_slot is not None:
                            live_protected.add(live_sel.rollback_slot.lower())
                        if entry.name.lower() in live_protected:
                            retained.append(entry.name)
                            continue
                        target_batch = _ensure_batch_dir()
                        detached_path = target_batch / f"{detach_idx}-{entry.name}"
                        detach_idx += 1
                        replace_dir_atomic(entry, detached_path, timeout=0.05)
                        detached_targets.append((entry.name, detached_path))

            if staging_root.is_dir():
                for entry in sorted(staging_root.iterdir()):
                    check_ordinary_path(entry, root=staging_root)
                    if entry.name.endswith(".lock"):
                        stage_name = entry.name.removesuffix(".lock")
                        if stage_lock_is_active(staging_root, stage_name):
                            continue
                        if not (staging_root / stage_name).exists():
                            entry.unlink(missing_ok=True)
                        continue
                    if stage_lock_is_active(staging_root, entry.name):
                        retained.append(entry.name)
                        continue
                    if entry.is_dir():
                        target_batch = _ensure_batch_dir()
                        detached_path = target_batch / f"{detach_idx}-{entry.name}"
                        detach_idx += 1
                        replace_dir_atomic(entry, detached_path, timeout=0.05)
                        (staging_root / f"{entry.name}.lock").unlink(missing_ok=True)
                        detached_targets.append((entry.name, detached_path))

            if trash_root.is_dir():
                for entry in sorted(trash_root.iterdir()):
                    check_ordinary_path(entry, root=trash_root)
                    if entry.name.endswith(".lock"):
                        stale_name = entry.name.removesuffix(".lock")
                        if not (trash_root / stale_name).exists():
                            probe = try_acquire_trash_batch_lock(trash_root, stale_name)
                            if probe is not None:
                                probe[0].release()
                                probe[1].unlink(missing_ok=True)
                        continue
                    if batch_dir is not None and entry == batch_dir:
                        continue
                    if entry.is_dir():
                        adopted = try_acquire_trash_batch_lock(trash_root, entry.name)
                        if adopted is not None:
                            lock_stack.callback(
                                release_trash_batch_lock, adopted[0], adopted[1], entry,
                            )
                            stale_batches.append(entry)

        removed: list[str] = []
        if batch_dir is not None:
            for orig_name, detached_path in detached_targets:
                remove_ordinary_tree(detached_path, root=batch_dir)
                removed.append(orig_name)
            remove_ordinary_tree(batch_dir, root=trash_root)

        for stale_dir in stale_batches:
            remove_ordinary_tree(stale_dir, root=trash_root)

    if trash_root.is_dir():
        try:
            trash_root.rmdir()
        except OSError:
            pass

    return CleanupResult(removed=tuple(removed), retained=tuple(retained))
