"""Selection markers and dual-layout + legacy ``versioned_runtime`` slot receipts."""
from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from ._dual_layout_fs import (
    COMPLETE_MARKER as COMPLETE_MARKER,
    DEFAULT_IGNORE_DIRS,
    DEFAULT_IGNORE_SUFFIXES,
    check_ordinary_path,
    hash_source_closure,
    is_link_or_reparse_point,
    runtime_operation_lock,
    write_atomic,
)
from ._dual_layout_runtime import (
    PlatformKind,
    SELECTION_MARKER,
    collect_local_dependency_closure,
    host_platform as _host_platform,
    legacy_slot_python as _legacy_slot_python,
    read_package_metadata as _read_package_metadata,
    validate_slot_id as _validate_slot_id,
)

LayoutKind = Literal["app", "plugin", "service", "standalone"]

CURRENT_MARKER = "current-version"
ROLLBACK_MARKER = "last-known-good"
SLOT_RECEIPT_SCHEMA = "copilot-extensions.dual-layout-slot"
_DOMAIN_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_SLOT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")
_SERVICE_DOMAIN_ALIASES: dict[str, str] = {"pr": "pull-requests"}
_NON_AGENT_DOMAINS: frozenset[str] = frozenset({
    "budget-guidance",
    "context-handoff",
    "customizing-copilot",
    "efforts",
    "fleet-manager",
    "harness-knowledge",
    "visions",
    "worktree-manager",
    "wsl-setup",
})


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


@dataclass(frozen=True)
class SelectionState:
    """Atomic active + rollback slot selection state for a runtime root."""

    current_slot: str | None
    rollback_slot: str | None


def _read_legacy_marker(
    runtime_root: Path, marker_name: str, *, allow_malformed: bool = False,
) -> str | None:
    marker = runtime_root / marker_name
    if not marker.exists() and not is_link_or_reparse_point(marker):
        return None
    check_ordinary_path(marker, root=runtime_root)
    if not marker.is_file():
        raise ValueError(f"Legacy marker is not an ordinary file: {marker}")
    try:
        value = marker.read_text(encoding="utf-8").strip()
        return _validate_slot_id(value) if value else None
    except (UnicodeError, ValueError):
        if allow_malformed:
            return None
        raise


def _parse_selection_text(text: str, marker: Path) -> SelectionState:
    current: str | None = None
    rollback: str | None = None
    seen_current = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        key, sep, raw = line.partition("=")
        if not sep or key not in {"CURRENT_SLOT", "ROLLBACK_SLOT"}:
            raise ValueError(f"Malformed selection marker line in {marker}: {raw_line!r}")
        value = raw.strip()
        if key == "CURRENT_SLOT":
            if not value:
                raise ValueError(f"Empty CURRENT_SLOT in selection marker: {marker}")
            current = _validate_slot_id(value)
            seen_current = True
        elif key == "ROLLBACK_SLOT" and value:
            rollback = _validate_slot_id(value)
    if not seen_current:
        raise ValueError(f"Selection marker missing CURRENT_SLOT: {marker}")
    return SelectionState(current_slot=current, rollback_slot=rollback)


def read_selection(runtime_root: Path, *, allow_malformed: bool = False) -> SelectionState:
    """Read the authoritative single-file selection (falling back to legacy markers)."""
    check_ordinary_path(runtime_root)
    selection_file = runtime_root / SELECTION_MARKER
    if selection_file.exists() or is_link_or_reparse_point(selection_file):
        check_ordinary_path(selection_file, root=runtime_root)
        if not selection_file.is_file():
            raise ValueError(f"Selection marker is not an ordinary file: {selection_file}")
        try:
            text = selection_file.read_text(encoding="utf-8")
            return _parse_selection_text(text, selection_file)
        except (UnicodeError, ValueError):
            if allow_malformed:
                return SelectionState(current_slot=None, rollback_slot=None)
            raise
    return SelectionState(
        current_slot=_read_legacy_marker(runtime_root, CURRENT_MARKER, allow_malformed=allow_malformed),
        rollback_slot=_read_legacy_marker(runtime_root, ROLLBACK_MARKER, allow_malformed=allow_malformed),
    )


def read_incumbent_selection(runtime_root: Path) -> SelectionState:
    """Read incumbent selection for reuse/rollback while treating corrupt content as unavailable.

    Path-safety checks (links, reparse points, non-ordinary files) still fail closed.
    """
    return read_selection(runtime_root, allow_malformed=True)


def sync_legacy_markers(
    runtime_root: Path, current_slot: str, rollback_slot: str | None,
) -> tuple[str, ...]:
    """Best-effort sync of legacy compatibility markers after authoritative ``current-selection`` commit."""
    _validate_slot_id(current_slot)
    if rollback_slot is not None:
        _validate_slot_id(rollback_slot)
    current_path = runtime_root / CURRENT_MARKER
    rollback_path = runtime_root / ROLLBACK_MARKER
    warnings: list[str] = []
    try:
        check_ordinary_path(current_path, root=runtime_root)
        if current_path.exists() and not current_path.is_file():
            raise ValueError(f"Selection marker target is not an ordinary file: {current_path}")
        write_atomic(current_path, (current_slot + "\n").encode("utf-8"))
    except (OSError, ValueError) as exc:
        warnings.append(f"{CURRENT_MARKER}: {exc}")
    try:
        check_ordinary_path(rollback_path, root=runtime_root)
        if rollback_path.exists() and not rollback_path.is_file():
            raise ValueError(f"Selection marker target is not an ordinary file: {rollback_path}")
        if rollback_slot is not None:
            write_atomic(rollback_path, (rollback_slot + "\n").encode("utf-8"))
        elif rollback_path.exists() and not is_link_or_reparse_point(rollback_path):
            rollback_path.unlink(missing_ok=True)
    except (OSError, ValueError) as exc:
        warnings.append(f"{ROLLBACK_MARKER}: {exc}")
    return tuple(warnings)


def reconcile_legacy_markers(runtime_root: Path) -> tuple[str, ...]:
    """Reconcile legacy compatibility markers from authoritative ``current-selection`` under ops lock."""
    with runtime_operation_lock(runtime_root):
        selection = read_selection(runtime_root)
        if selection.current_slot is None:
            return ()
        return sync_legacy_markers(runtime_root, selection.current_slot, selection.rollback_slot)


def publish_authoritative_selection(
    runtime_root: Path, current_slot: str, rollback_slot: str | None,
) -> None:
    """Validate marker targets and atomically publish ``current-selection`` (forward-only commit)."""
    _validate_slot_id(current_slot)
    if rollback_slot is not None:
        _validate_slot_id(rollback_slot)
    selection_path = runtime_root / SELECTION_MARKER
    current_path = runtime_root / CURRENT_MARKER
    rollback_path = runtime_root / ROLLBACK_MARKER
    for marker_path in (selection_path, current_path, rollback_path):
        check_ordinary_path(marker_path, root=runtime_root)
        if marker_path.exists() and not marker_path.is_file():
            raise ValueError(f"Selection marker target is not an ordinary file: {marker_path}")
    lines = [
        f"CURRENT_SLOT={current_slot}",
        f"ROLLBACK_SLOT={rollback_slot or ''}",
    ]
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    write_atomic(selection_path, payload)


def commit_selection(
    runtime_root: Path, current_slot: str, rollback_slot: str | None,
) -> tuple[str, ...]:
    """Atomically commit authoritative ``current-selection`` (forward-only), then sync legacy markers.

    Pre-commit path validation and the atomic ``current-selection`` replacement fail closed by
    raising. Once ``current-selection`` is published, the commit is forward-only: subsequent
    legacy compatibility-marker failures are returned as warning strings for separate reporting
    and reconciliation rather than rolling back the live selection or deleting its slot.
    """
    publish_authoritative_selection(runtime_root, current_slot, rollback_slot)
    return sync_legacy_markers(runtime_root, current_slot, rollback_slot)


def validate_legacy_receipt(data: object, slot_id: str) -> dict[str, Any] | None:
    """Validate a legacy ``versioned_runtime.mark_complete()`` completion receipt."""
    if not isinstance(data, dict):
        return None
    allowed = {"version", "completed_at", "pid", "payload_hash"}
    required = {"version", "completed_at", "pid"}
    if not required.issubset(data) or not set(data).issubset(allowed):
        return None
    if not isinstance(data["version"], str) or data["version"] != slot_id:
        return None
    if not isinstance(data["completed_at"], str) or not data["completed_at"].strip():
        return None
    pid = data["pid"]
    if not isinstance(pid, int) or isinstance(pid, bool) or pid < 0:
        return None
    if "payload_hash" in data and not isinstance(data["payload_hash"], str):
        return None
    return data


def is_legacy_receipt(receipt: dict[str, Any]) -> bool:
    return receipt.get("schema") != SLOT_RECEIPT_SCHEMA


def read_slot_receipt(slot: Path) -> dict[str, Any] | None:
    """Return the parsed dual-layout or legacy ``versioned_runtime`` receipt, or ``None``."""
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
    if not isinstance(data, dict):
        return None
    if data.get("schema") == SLOT_RECEIPT_SCHEMA:
        return data
    return validate_legacy_receipt(data, slot.name)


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
    """True when ``runtime_root/versions/<slot_id>`` carries a valid dual-layout or legacy receipt."""
    _validate_slot_id(slot_id)
    slot = runtime_root / "versions" / slot_id
    if is_link_or_reparse_point(slot) or not slot.is_dir():
        return False
    check_ordinary_path(slot, root=runtime_root)
    receipt = read_slot_receipt(slot)
    if receipt is None:
        return False
    if is_legacy_receipt(receipt):
        return receipt.get("version") == slot_id and _legacy_slot_python(slot) is not None
    if receipt.get("slot_id") != slot_id:
        return False
    if not (slot / "pyproject.toml").is_file() or is_link_or_reparse_point(slot / "pyproject.toml"):
        return False
    try:
        return _slot_runtime_paths(slot, receipt) is not None
    except ValueError:
        return False


def slot_matches_source(runtime_root: Path, slot_id: str, source: Any) -> bool:
    """True only when ``slot_id`` is complete AND matches the exact admitted source identity."""
    if not slot_is_complete(runtime_root, slot_id):
        return False
    receipt = read_slot_receipt(runtime_root / "versions" / slot_id)
    if receipt is None or is_legacy_receipt(receipt):
        return False
    return (
        receipt.get("slot_id") == slot_id
        and receipt.get("domain") == source.domain
        and receipt.get("layout") == source.layout
        and receipt.get("package_name") == source.package_name
        and receipt.get("runtime_version") == source.version
        and receipt.get("source_digest") == source.source_digest
    )


def find_reusable_slot(
    runtime_root: Path, base_slot_id: str, source: Any,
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


def allocate_fresh_slot_id(versions_dir: Path, base_slot_id: str) -> str:
    """Allocate a fresh non-colliding slot ID without ever displacing an existing slot directory."""
    base_path = versions_dir / base_slot_id
    if not base_path.exists() and not is_link_or_reparse_point(base_path):
        return base_slot_id
    while True:
        candidate = _validate_slot_id(f"{base_slot_id}-g{uuid.uuid4().hex[:8]}")
        cand_path = versions_dir / candidate
        if not cand_path.exists() and not is_link_or_reparse_point(cand_path):
            return candidate


def select_next_rollback(
    runtime_root: Path, selection: SelectionState, next_slot_id: str,
) -> str | None:
    """Capture the incumbent slot as rollback anchor when complete (dual-layout or legacy)."""
    previous = selection.current_slot
    if previous is not None and previous != next_slot_id and slot_is_complete(runtime_root, previous):
        return previous
    return selection.rollback_slot
