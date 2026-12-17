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
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from single_instance_lease import OperationLock

from ._dual_layout_fs import (
    DEFAULT_IGNORE_DIRS,
    DEFAULT_IGNORE_SUFFIXES,
    LEASE_SCHEMA,
    acquire_stage_lock,
    assert_tree_has_no_links,
    check_ordinary_path,
    copy_ordinary_tree,
    hash_ordinary_tree,
    is_link_or_reparse_point,
    probe_lease_file,
    remove_ordinary_tree,
    replace_dir_atomic,
    runtime_operation_lock,
    stage_lock_is_active,
    write_atomic,
)
from ._dual_layout_runtime import (
    BuiltRuntime,
    LEASES_DIR,
    PlatformKind,
    SELECTION_MARKER,
    build_slot_runtime,
    host_platform as _host_platform,
    read_package_metadata as _read_package_metadata,
    render_domain_binstubs,
    validate_slot_id as _validate_slot_id,
    verify_slot_readiness,
)

__all__ = [
    "BuiltRuntime",
    "COMPLETE_MARKER",
    "CURRENT_MARKER",
    "CleanupResult",
    "DualLayoutSource",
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
    "assert_tree_has_no_links",
    "build_slot_runtime",
    "check_ordinary_path",
    "command_name_for_domain",
    "hash_ordinary_tree",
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

COMPLETE_MARKER = ".install-complete.json"
CURRENT_MARKER = "current-version"
ROLLBACK_MARKER = "last-known-good"
STAGING_DIR = "staging"
_SLOT_RECEIPT_SCHEMA = "copilot-extensions.dual-layout-slot"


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


@dataclass(frozen=True)
class SelectionState:
    """Atomic active + rollback slot selection state for a runtime root."""

    current_slot: str | None
    rollback_slot: str | None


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
            digest = hash_ordinary_tree(
                candidate,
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


def _read_legacy_marker(runtime_root: Path, marker_name: str) -> str | None:
    marker = runtime_root / marker_name
    if not marker.exists() and not is_link_or_reparse_point(marker):
        return None
    check_ordinary_path(marker, root=runtime_root)
    if not marker.is_file():
        return None
    value = marker.read_text(encoding="utf-8").strip()
    return _validate_slot_id(value) if value else None


def read_selection(runtime_root: Path) -> SelectionState:
    """Read the authoritative single-file selection (falling back to legacy markers)."""
    check_ordinary_path(runtime_root)
    selection_file = runtime_root / SELECTION_MARKER
    if selection_file.exists() or is_link_or_reparse_point(selection_file):
        check_ordinary_path(selection_file, root=runtime_root)
        if not selection_file.is_file():
            raise ValueError(f"Selection marker is not an ordinary file: {selection_file}")
        current: str | None = None
        rollback: str | None = None
        for line in selection_file.read_text(encoding="utf-8").splitlines():
            key, sep, raw = line.partition("=")
            if not sep:
                continue
            value = raw.strip()
            if key == "CURRENT_SLOT" and value:
                current = _validate_slot_id(value)
            elif key == "ROLLBACK_SLOT" and value:
                rollback = _validate_slot_id(value)
        return SelectionState(current_slot=current, rollback_slot=rollback)
    return SelectionState(
        current_slot=_read_legacy_marker(runtime_root, CURRENT_MARKER),
        rollback_slot=_read_legacy_marker(runtime_root, ROLLBACK_MARKER),
    )


def _commit_selection(runtime_root: Path, current_slot: str, rollback_slot: str | None) -> None:
    """Atomically publish active + rollback slots in ONE temp+fsync+replace file."""
    _validate_slot_id(current_slot)
    lines = [f"CURRENT_SLOT={current_slot}"]
    if rollback_slot is not None:
        _validate_slot_id(rollback_slot)
        lines.append(f"ROLLBACK_SLOT={rollback_slot}")
    else:
        lines.append("ROLLBACK_SLOT=")
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    write_atomic(runtime_root / SELECTION_MARKER, payload)


def read_slot_receipt(slot: Path) -> dict[str, Any] | None:
    """Return the parsed completion receipt for ``slot``, or ``None`` if incomplete."""
    if is_link_or_reparse_point(slot) or not slot.is_dir():
        return None
    marker = slot / COMPLETE_MARKER
    if not marker.exists() and not is_link_or_reparse_point(marker):
        return None
    check_ordinary_path(marker, root=slot)
    if not marker.is_file():
        return None
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema") != _SLOT_RECEIPT_SCHEMA:
        return None
    return data


def _slot_runtime_paths(slot: Path, receipt: dict[str, Any]) -> tuple[Path, Path, Path] | None:
    py_rel = receipt.get("python_relpath")
    ep_rel = receipt.get("entrypoint_relpath")
    run_rel = receipt.get("runner_relpath")
    if not (isinstance(py_rel, str) and isinstance(ep_rel, str) and isinstance(run_rel, str)):
        return None
    if not (py_rel and ep_rel and run_rel):
        return None
    py_path = slot / py_rel
    ep_path = slot / ep_rel
    run_path = slot / run_rel
    for item in (py_path, ep_path, run_path):
        check_ordinary_path(item, root=slot)
        if not item.is_file():
            return None
    return py_path, ep_path, run_path


def slot_is_complete(runtime_root: Path, slot_id: str) -> bool:
    """True when ``runtime_root/versions/<slot_id>`` carries a valid receipt and built runtime."""
    _validate_slot_id(slot_id)
    slot = runtime_root / "versions" / slot_id
    if is_link_or_reparse_point(slot) or not slot.is_dir():
        return False
    check_ordinary_path(slot, root=runtime_root)
    receipt = read_slot_receipt(slot)
    if receipt is None or receipt.get("slot_id") != slot_id:
        return False
    if not (slot / "pyproject.toml").is_file() or is_link_or_reparse_point(slot / "pyproject.toml"):
        return False
    try:
        return _slot_runtime_paths(slot, receipt) is not None
    except ValueError:
        return False


def slot_matches_source(runtime_root: Path, slot_id: str, source: DualLayoutSource) -> bool:
    """True only when ``slot_id`` is complete AND matches the exact admitted source identity."""
    if not slot_is_complete(runtime_root, slot_id):
        return False
    receipt = read_slot_receipt(runtime_root / "versions" / slot_id)
    if receipt is None:
        return False
    return (
        receipt.get("slot_id") == slot_id
        and receipt.get("domain") == source.domain
        and receipt.get("layout") == source.layout
        and receipt.get("package_name") == source.package_name
        and receipt.get("runtime_version") == source.version
        and receipt.get("source_digest") == source.source_digest
    )


def _write_binstubs(
    command: str,
    runtime_root: Path,
    bin_dir: Path,
    *,
    platform_name: PlatformKind | None = None,
) -> tuple[Path, ...]:
    check_ordinary_path(runtime_root)
    check_ordinary_path(bin_dir)
    written: list[Path] = []
    for name, body in render_domain_binstubs(command, runtime_root, platform_name=platform_name).items():
        target = bin_dir / name
        write_atomic(target, body.encode("utf-8"), executable=(not name.endswith((".cmd", ".ps1"))))
        written.append(target)
    return tuple(written)


def repair_domain_binstubs(
    command: str,
    runtime_root: Path,
    bin_dir: Path,
    *,
    platform_name: PlatformKind | None = None,
) -> tuple[Path, ...]:
    """Write or repair ``PATH`` binstubs for a complete, selected generation under shared lock."""
    with runtime_operation_lock(runtime_root):
        selection = read_selection(runtime_root)
        if selection.current_slot is None or not slot_is_complete(runtime_root, selection.current_slot):
            raise RuntimeError(f"Cannot repair binstubs for {command}: no complete active generation")
        return _write_binstubs(command, runtime_root, bin_dir, platform_name=platform_name)


@contextmanager
def acquire_slot_lease(runtime_root: Path, slot_id: str) -> Iterator[Path]:
    """Acquire an OS-locked keeper lease on ``slot_id`` coordinated with pruning."""
    _validate_slot_id(slot_id)
    with runtime_operation_lock(runtime_root):
        if not slot_is_complete(runtime_root, slot_id):
            raise RuntimeError(f"Cannot lease incomplete or absent slot: {slot_id}")
        leases_dir = runtime_root / LEASES_DIR
        check_ordinary_path(leases_dir, root=runtime_root)
        leases_dir.mkdir(parents=True, exist_ok=True)
        lease_path = (leases_dir / f"{slot_id}-{os.getpid()}-{uuid.uuid4().hex[:8]}.lease").resolve()
        write_atomic(
            lease_path,
            (json.dumps({"schema": LEASE_SCHEMA, "slot_id": slot_id, "pid": os.getpid()}) + "\n").encode("utf-8"),
        )
        lock = OperationLock(lease_path)
        lock.acquire()
    try:
        yield lease_path
    finally:
        lock.release()
        lease_path.unlink(missing_ok=True)


def _built_from_receipt(receipt: dict[str, Any]) -> BuiltRuntime:
    return BuiltRuntime(
        python_relpath=str(receipt["python_relpath"]),
        entrypoint_relpath=str(receipt["entrypoint_relpath"]),
        runner_relpath=str(receipt["runner_relpath"]),
        import_name=str(receipt["import_name"]),
    )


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
    slot_id = make_slot_id(resolved.version, resolved.layout, resolved.source_digest)
    versions_dir = runtime_root / "versions"
    staging_root = runtime_root / STAGING_DIR
    slot = versions_dir / slot_id
    builder = build_slot_runtime if runtime_builder is None else runtime_builder

    reusable = False
    with runtime_operation_lock(runtime_root):
        check_ordinary_path(versions_dir, root=runtime_root)
        check_ordinary_path(staging_root, root=runtime_root)
        versions_dir.mkdir(parents=True, exist_ok=True)
        staging_root.mkdir(parents=True, exist_ok=True)
        reusable = slot_matches_source(runtime_root, slot_id, resolved)

    if not reusable:
        stage_name = f"stage-{slot_id}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        staging = staging_root / stage_name
        stage_lock = acquire_stage_lock(staging_root, stage_name)
        stage_lock_path = staging_root.resolve() / f"{stage_name}.lock"
        try:
            copy_ordinary_tree(resolved.path, staging)
            built = builder(staging, resolved, command, plat)
            verify_slot_readiness(staging, built=built, platform_name=plat, extra_probe=readiness_check)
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
            with runtime_operation_lock(runtime_root):
                check_ordinary_path(slot, root=runtime_root)
                if slot.exists() and not slot_matches_source(runtime_root, slot_id, resolved):
                    retired = staging_root / f"incomplete-{slot_id}-{uuid.uuid4().hex[:8]}"
                    replace_dir_atomic(slot, retired)
                    remove_ordinary_tree(retired, root=runtime_root)
                if not slot.exists():
                    replace_dir_atomic(staging, slot)
                selection = read_selection(runtime_root)
                previous = selection.current_slot
                next_rollback = (
                    previous
                    if previous is not None and previous != slot_id and slot_is_complete(runtime_root, previous)
                    else selection.rollback_slot
                )
                binstubs = _write_binstubs(command, runtime_root, bin_dir, platform_name=plat)
                _commit_selection(runtime_root, slot_id, next_rollback)
        except BaseException:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            raise
        finally:
            stage_lock.release()
            stage_lock_path.unlink(missing_ok=True)
    else:
        existing_receipt = read_slot_receipt(slot)
        if existing_receipt is None:
            raise RuntimeError(f"Slot receipt disappeared before activation: {slot}")
        verify_slot_readiness(
            slot, built=_built_from_receipt(existing_receipt), platform_name=plat, extra_probe=readiness_check,
        )
        with runtime_operation_lock(runtime_root):
            if not slot_matches_source(runtime_root, slot_id, resolved):
                raise RuntimeError(f"Slot identity changed during readiness verification: {slot_id}")
            selection = read_selection(runtime_root)
            previous = selection.current_slot
            next_rollback = (
                previous
                if previous is not None and previous != slot_id and slot_is_complete(runtime_root, previous)
                else selection.rollback_slot
            )
            binstubs = _write_binstubs(command, runtime_root, bin_dir, platform_name=plat)
            _commit_selection(runtime_root, slot_id, next_rollback)

    predecessor_retired = True
    predecessor_warning: str | None = None
    if previous is not None and previous != slot_id and retire_predecessor is not None:
        try:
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
) -> RollbackResult:
    """Atomically roll back selection and binstubs to a prior complete slot."""
    plat = _host_platform() if platform_name is None else platform_name
    check_ordinary_path(runtime_root)
    check_ordinary_path(bin_dir)
    domain = normalize_domain_id(identifier)
    command = command_name_for_domain(domain)

    with runtime_operation_lock(runtime_root):
        selection = read_selection(runtime_root)
        current = selection.current_slot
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
        verify_slot_readiness(slot, built=_built_from_receipt(receipt), platform_name=plat)
        restored_layout = str(receipt.get("layout", "unknown"))
        restored_version = str(receipt.get("runtime_version", candidate))
        next_rollback = (
            current
            if current is not None and current != candidate and slot_is_complete(runtime_root, current)
            else selection.rollback_slot
        )
        binstubs = _write_binstubs(command, runtime_root, bin_dir, platform_name=plat)
        _commit_selection(runtime_root, candidate, next_rollback)
        return RollbackResult(
            domain=domain,
            restored_slot=candidate,
            restored_version=restored_version,
            restored_layout=restored_layout,
            previous_slot=current,
            slot=slot,
            binstubs=binstubs,
        )


def _live_leased_slots(runtime_root: Path) -> set[str]:
    leases = runtime_root / LEASES_DIR
    if not leases.exists() and not is_link_or_reparse_point(leases):
        return set()
    check_ordinary_path(leases, root=runtime_root)
    if not leases.is_dir():
        raise ValueError(f"Leases root is not an ordinary directory: {leases}")
    active: set[str] = set()
    for entry in sorted(leases.iterdir()):
        check_ordinary_path(entry, root=leases)
        if entry.is_file():
            is_live, slot_id = probe_lease_file(entry, leases_root=leases)
            if is_live:
                if slot_id and _SLOT_ID_RE.fullmatch(slot_id):
                    active.add(slot_id)
                active.add(entry.stem)
            else:
                entry.unlink(missing_ok=True)
        elif entry.is_dir():
            active.add(entry.name)
    return active


def prune_retired_slots(runtime_root: Path) -> CleanupResult:
    """Reclaim unreferenced retired slots and abandoned staging dirs under shared lock."""
    check_ordinary_path(runtime_root)
    with runtime_operation_lock(runtime_root):
        versions_dir = runtime_root / "versions"
        staging_root = runtime_root / STAGING_DIR
        for root_dir in (versions_dir, staging_root):
            if root_dir.exists() or is_link_or_reparse_point(root_dir):
                check_ordinary_path(root_dir, root=runtime_root)
                if not root_dir.is_dir():
                    raise ValueError(f"Prune root is not an ordinary directory: {root_dir}")

        protected = _live_leased_slots(runtime_root)
        selection = read_selection(runtime_root)
        if selection.current_slot is not None:
            protected.add(selection.current_slot)
        if selection.rollback_slot is not None:
            protected.add(selection.rollback_slot)

        removed: list[str] = []
        retained: list[str] = []

        if versions_dir.is_dir():
            for entry in sorted(versions_dir.iterdir()):
                check_ordinary_path(entry, root=versions_dir)
                if entry.name in protected:
                    retained.append(entry.name)
                    continue
                if entry.is_dir():
                    remove_ordinary_tree(entry, root=versions_dir)
                    removed.append(entry.name)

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
                    remove_ordinary_tree(entry, root=staging_root)
                    (staging_root / f"{entry.name}.lock").unlink(missing_ok=True)
                    removed.append(entry.name)

        return CleanupResult(removed=tuple(removed), retained=tuple(retained))
