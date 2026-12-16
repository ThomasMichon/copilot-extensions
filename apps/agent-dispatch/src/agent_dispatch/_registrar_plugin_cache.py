"""Cached, on-demand plugin-root registrar discovery for agent-dispatch.

Eliminates per-session ``register-dispatch-companion`` ``sessionStart`` drop-in
hooks by walking active plugin roots resolved via :mod:`plugin_activation` for
``references/agent-dispatch/registrar`` directories directly on demand, bounded
by a thread-safe TTL + mtime fingerprint cache.
"""

from __future__ import annotations

import os
import stat
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Generic, TypeVar

from dropin_registry import EntryDecision, EntryStatus, Finding, ScanAuthority, scan_directory
from plugin_activation import ActivationReport, ActivePlugin

REGISTRAR_REL = "references/agent-dispatch/registrar"
DEFAULT_CACHE_TTL_S = 30.0
DISCOVERY_CACHE_TTL_ENV = "AGENT_DISPATCH_DISCOVERY_CACHE_TTL_S"
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400

_ENV_KEYS = (
    "HOME",
    "USERPROFILE",
    "COPILOT_HOME",
    "AGENT_HOME",
    "AGENT_WORKTREES_HOME",
    "AGENT_DISPATCH_HOME",
    "AGENT_DISPATCH_REGISTRAR_DROPINS_DIR",
    "COPILOT_EXTENSIONS_CONTEXT",
    "COPILOT_EXTENSIONS_INSTALL_CONTEXT",
)

T = TypeVar("T")


def cache_ttl_seconds() -> float:
    raw = os.environ.get(DISCOVERY_CACHE_TTL_ENV)
    if raw is None or not raw.strip():
        return DEFAULT_CACHE_TTL_S
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_CACHE_TTL_S
    return max(0.0, value)


def _env_fingerprint() -> tuple[tuple[str, str | None], ...]:
    return tuple((key, os.environ.get(key)) for key in _ENV_KEYS)


def _stat_token(path: Path) -> tuple[str, bool, int, int]:
    try:
        info = path.stat()
    except OSError:
        return (str(path), False, 0, 0)
    return (str(path), True, info.st_mtime_ns, info.st_size)


def _base_watch_paths(registry_dir: Path) -> list[Path]:
    paths: list[Path] = [registry_dir]
    try:
        if registry_dir.is_dir():
            for child in sorted(registry_dir.iterdir()):
                if child.suffix == ".json":
                    paths.append(child)
    except OSError:
        pass
    copilot_home = Path(
        os.environ.get("COPILOT_HOME") or (Path.home() / ".copilot")
    ).expanduser()
    paths.append(copilot_home / "settings.json")
    paths.append(copilot_home / "installed-plugins")
    wt_home = os.environ.get("AGENT_WORKTREES_HOME")
    if wt_home:
        reg_dir = Path(wt_home).expanduser()
    elif os.environ.get("AGENT_HOME"):
        reg_dir = Path(os.environ["AGENT_HOME"]).expanduser() / ".agent-worktrees"
    else:
        from .install_paths import worktrees_registry_dir

        reg_dir = worktrees_registry_dir()
    paths.append(reg_dir / "repos.yaml")
    paths.append(reg_dir / "projects.yaml")
    return paths


def build_fingerprint(
    registry_dir: Path,
    extra_paths: Iterable[Path] = (),
) -> tuple[tuple[str, bool, int, int], ...]:
    seen: dict[str, Path] = {}
    for path in _base_watch_paths(registry_dir):
        seen[str(path)] = path
    for path in extra_paths:
        seen[str(path)] = path
    return tuple(_stat_token(seen[key]) for key in sorted(seen))


@dataclass(frozen=True)
class _CacheEntry(Generic[T]):
    stored_at: float
    env_key: tuple[tuple[str, str | None], ...]
    watched_extra: tuple[Path, ...]
    fingerprint: tuple[tuple[str, bool, int, int], ...]
    report: T


class RegistrarDiscoveryCache(Generic[T]):
    """Thread-safe TTL + mtime-invalidated registrar discovery cache."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, bool], _CacheEntry[T]] = {}

    def get(
        self,
        registry_dir: Path,
        *,
        walk_plugins: bool,
        ttl_seconds: float | None = None,
    ) -> T | None:
        ttl = cache_ttl_seconds() if ttl_seconds is None else max(0.0, ttl_seconds)
        if ttl <= 0.0:
            return None
        key = (str(registry_dir), walk_plugins)
        with self._lock:
            entry = self._entries.get(key)
        if entry is None:
            return None
        if (time.monotonic() - entry.stored_at) >= ttl:
            return None
        if _env_fingerprint() != entry.env_key:
            return None
        if build_fingerprint(registry_dir, entry.watched_extra) != entry.fingerprint:
            return None
        return entry.report

    def put(
        self,
        registry_dir: Path,
        *,
        walk_plugins: bool,
        report: T,
        watched_extra: Sequence[Path] = (),
    ) -> None:
        extra = tuple(dict.fromkeys(watched_extra))
        entry = _CacheEntry(
            stored_at=time.monotonic(),
            env_key=_env_fingerprint(),
            watched_extra=extra,
            fingerprint=build_fingerprint(registry_dir, extra),
            report=report,
        )
        with self._lock:
            self._entries[(str(registry_dir), walk_plugins)] = entry

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


def _is_reparse(info: os.stat_result) -> bool:
    return bool(
        getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
        or getattr(info, "st_reparse_tag", 0)
    )


@dataclass(frozen=True)
class RegistrarPluginSweep:
    """Cached raw active-plugin registrar root sweep independent of ``previous``."""

    activation: ActivationReport
    roots: tuple[tuple[str, Path, Path], ...]


def is_plugin_registrar_entry(entry_key: str) -> bool:
    """Return True when ``entry_key`` identifies a direct active-plugin registrar dir."""
    normalized = entry_key.replace("\\", "/")
    return normalized.endswith("/" + REGISTRAR_REL) or normalized == REGISTRAR_REL


def discover_plugin_registrar_roots(
    activation: ActivationReport,
) -> list[tuple[str, Path, Path]]:
    """Return at most one authoritative ``(plugin_source, canonical_root, registrar_dir)`` per source."""
    if activation.authority is ScanAuthority.INDETERMINATE:
        return []
    discovered: list[tuple[str, Path, Path]] = []
    for source, active in sorted(activation.active.items()):
        # Order authoritative primary root (`active.root`) ahead of secondary roots
        # so dual global + project-local installs never emit duplicate candidates.
        primary_root: Path | None = None
        try:
            primary_root = active.root.resolve(strict=True)
        except OSError:
            primary_root = None

        ordered_roots = sorted(
            active.live_roots,
            key=lambda sel: (
                0
                if primary_root is not None
                and sel.root.resolve() == primary_root
                else 1,
                str(sel.root),
            ),
        )
        for selected in ordered_roots:
            try:
                root_info = selected.root.lstat()
                if (
                    not stat.S_ISDIR(root_info.st_mode)
                    or stat.S_ISLNK(root_info.st_mode)
                    or _is_reparse(root_info)
                ):
                    continue
                canonical_root = selected.root.resolve(strict=True)
            except OSError:
                continue
            current = canonical_root
            missing_or_unsafe = False
            for part in ("references", "agent-dispatch", "registrar"):
                current = current / part
                try:
                    part_info = current.lstat()
                except OSError:
                    missing_or_unsafe = True
                    break
                if (
                    not stat.S_ISDIR(part_info.st_mode)
                    or stat.S_ISLNK(part_info.st_mode)
                    or _is_reparse(part_info)
                ):
                    missing_or_unsafe = True
                    break
            if missing_or_unsafe:
                continue
            try:
                canonical_target = current.resolve(strict=True)
                canonical_target.relative_to(canonical_root)
            except (OSError, ValueError):
                continue
            discovered.append((source, canonical_root, canonical_target))
            break
    return discovered


def merge_active_plugin_registrars(
    *,
    root: Path,
    entries: dict[str, Any],
    prior: Mapping[str, Any],
    observed_sources: set[str],
    current_activation: Callable[[], ActivationReport],
    sweep_cache: RegistrarDiscoveryCache[RegistrarPluginSweep],
    use_cache: bool,
    bypass_sweep_cache: bool,
    decl_suffixes: tuple[str, ...],
    registry_name: str,
    make_manifest: Callable[..., Any],
    classify_declaration: Callable[..., EntryDecision[Any]],
    manifest_identity_matches: Callable[..., bool],
    make_candidate: Callable[..., Any],
    ensure_indeterminate_remedy: Callable[[Finding], Finding],
    activation_advisories: Callable[[Path, str, EntryDecision[ActivePlugin]], list[Finding]],
    make_finding: Callable[..., Finding],
) -> tuple[ActivationReport, list[Finding], list[Path]]:
    """Merge direct active-plugin registrar dirs into ``entries`` with TTL/mtime caching."""
    sweep: RegistrarPluginSweep | None = None
    if use_cache and not bypass_sweep_cache:
        sweep = sweep_cache.get(root, walk_plugins=True)
    if sweep is None:
        activation = current_activation()
        discovered_roots = tuple(discover_plugin_registrar_roots(activation))
        sweep = RegistrarPluginSweep(activation=activation, roots=discovered_roots)
        sweep_watch: list[Path] = []
        for _src, c_root, r_target in discovered_roots:
            sweep_watch.append(c_root / "plugin.json")
            sweep_watch.append(r_target)
        if use_cache and not bypass_sweep_cache:
            sweep_cache.put(
                root, walk_plugins=True, report=sweep, watched_extra=sweep_watch
            )
    activation = sweep.activation
    plugin_scan_findings: list[Finding] = []
    watched_extra: list[Path] = []
    covered_identities = {
        (cand.manifest.plugin, cand.manifest.plugin_root, cand.manifest.registrar)
        for cand in entries.values()
    }
    for cand in entries.values():
        for decl_key in sorted(cand.declaration_entries):
            watched_extra.append(Path(decl_key))
    for source, canonical_root, registrar_target in sweep.roots:
        watched_extra.append(canonical_root / "plugin.json")
        watched_extra.append(registrar_target)
        identity = (source, str(canonical_root), REGISTRAR_REL)
        if identity in covered_identities:
            continue
        # If there is a single legacy registrar.d drop-in for this source whose
        # identity points at a stale/mismatched root, prefer the live active-plugin
        # root over the stale drop-in. Leave genuine duplicate drop-ins (>1) intact
        # so `_quarantine_source_duplicates` still flags them.
        legacy_keys = [
            key
            for key, cand in entries.items()
            if cand.manifest.plugin == source and not is_plugin_registrar_entry(key)
        ]
        if len(legacy_keys) > 1:
            continue
        if len(legacy_keys) == 1:
            del entries[legacy_keys[0]]
        observed_sources.add(source)
        active_decision = activation.decisions.get(source)
        active_plugin = active_decision.value if active_decision is not None else None
        synth_manifest = make_manifest(
            plugin=source,
            plugin_root=str(canonical_root),
            registrar=REGISTRAR_REL,
            source_path=str(registrar_target),
        )

        def _classify_plugin_decl(
            decl_path: Path,
            *,
            _manifest: Any = synth_manifest,
            _root: Path = canonical_root,
            _plugin: ActivePlugin | None = active_plugin,
        ) -> EntryDecision[Any]:
            return classify_declaration(
                decl_path,
                manifest=_manifest,
                plugin_root=_root,
                active_plugin=_plugin,
            )

        decl_snapshot = scan_directory(
            registrar_target,
            _classify_plugin_decl,
            registry=registry_name,
            suffixes=decl_suffixes,
        )
        for decl_key in sorted(decl_snapshot.decisions):
            watched_extra.append(Path(decl_key))
        prior_cand = prior.get(str(registrar_target))
        prior_decls = (
            prior_cand.declaration_entries
            if prior_cand is not None
            and manifest_identity_matches(
                synth_manifest, prior_cand, canonical_root=canonical_root
            )
            else None
        )
        decl_entries = decl_snapshot.reconcile(prior_decls)
        plugin_scan_findings.extend(
            ensure_indeterminate_remedy(finding) for finding in decl_snapshot.findings
        )
        if (
            active_decision is not None
            and active_decision.status is EntryStatus.ACTIVE_WITH_ADVISORY
        ):
            plugin_scan_findings.extend(
                activation_advisories(registrar_target, source, active_decision)
            )
        entries[str(registrar_target)] = make_candidate(
            synth_manifest, canonical_root, decl_entries
        )
        covered_identities.add(identity)

    for prev_key, prev_cand in prior.items():
        if prev_key in entries or not is_plugin_registrar_entry(prev_key):
            continue
        prev_source = prev_cand.manifest.plugin
        if activation.authority is ScanAuthority.INDETERMINATE:
            entries[prev_key] = prev_cand
            observed_sources.add(prev_source)
            plugin_scan_findings.append(
                make_finding(
                    prev_key,
                    "entry-indeterminate",
                    status="indeterminate",
                    target=prev_cand.manifest.plugin_root,
                    owner=prev_source,
                    detail="effective plugin activation evidence is indeterminate; retaining prior candidate",
                )
            )
            continue
        prev_decision = activation.decisions.get(prev_source)
        if (
            prev_decision is not None
            and prev_decision.status is EntryStatus.INDETERMINATE
        ):
            entries[prev_key] = prev_cand
            observed_sources.add(prev_source)
            plugin_scan_findings.append(
                make_finding(
                    prev_key,
                    "entry-indeterminate",
                    status="indeterminate",
                    target=prev_cand.manifest.plugin_root,
                    owner=prev_source,
                    detail="plugin activation decision is indeterminate; retaining prior candidate",
                )
            )
    return activation, plugin_scan_findings, watched_extra


def quarantine_plugin_duplicates(
    entries: Mapping[str, Any],
    make_finding: Callable[..., Finding],
) -> tuple[tuple[Any, ...], tuple[Finding, ...]]:
    claims: dict[str, list[Any]] = defaultdict(list)
    for _, candidate in sorted(entries.items()):
        for _, contributed in sorted(candidate.declaration_entries.items()):
            claims[contributed.declaration.name].append(contributed)
    active: list[Any] = []
    findings: list[Finding] = []
    for name, peers in sorted(claims.items()):
        if len(peers) == 1:
            active.append(peers[0])
            continue
        peer_paths = sorted(peer.source_path for peer in peers)
        for peer in peers:
            conflicts = [path for path in peer_paths if path != peer.source_path]
            findings.append(
                make_finding(
                    peer.source_path,
                    "duplicate",
                    target=name,
                    owner=peer.plugin,
                    detail="plugin declaration name is also claimed by " + ", ".join(conflicts),
                )
            )
    return tuple(active), tuple(findings)


def quarantine_source_duplicates(
    entries: Mapping[str, Any],
    make_finding: Callable[..., Finding],
) -> tuple[dict[str, Any], tuple[Finding, ...]]:
    by_source: dict[str, list[tuple[str, Any]]] = defaultdict(list)
    for entry, candidate in sorted(entries.items()):
        by_source[candidate.manifest.plugin].append((entry, candidate))
    active: dict[str, Any] = {}
    findings: list[Finding] = []
    for source, peers in sorted(by_source.items()):
        if len(peers) == 1:
            entry, candidate = peers[0]
            active[entry] = candidate
            continue
        peer_entries = [entry for entry, _ in peers]
        for entry, _ in peers:
            conflicts = [peer for peer in peer_entries if peer != entry]
            findings.append(
                make_finding(
                    entry,
                    "duplicate",
                    target=source,
                    owner=source,
                    detail="plugin source is also claimed by " + ", ".join(conflicts),
                )
            )
    return active, tuple(findings)


def retention_rejection(
    entry: str,
    candidate: Any,
    activation: ActivationReport,
    make_finding: Callable[..., Finding],
) -> Finding | None:
    """Return a definitive reason a last-known candidate may not be retained."""
    if activation.authority is ScanAuthority.INDETERMINATE:
        return None
    decision = activation.decisions.get(candidate.manifest.plugin)
    if decision is None:
        return make_finding(
            entry,
            "not-enabled",
            target=candidate.manifest.plugin_root,
            owner=candidate.manifest.plugin,
            detail="plugin is not enabled globally or in any registered project",
        )
    if decision.status is EntryStatus.INDETERMINATE:
        return None
    if decision.status is EntryStatus.INACTIVE or decision.value is None:
        cause = decision.findings[0]
        return make_finding(
            entry,
            cause.reason,
            target=cause.target or candidate.manifest.plugin_root,
            owner=candidate.manifest.plugin,
            detail=cause.detail,
        )
    live_roots = {selected.root for selected in decision.value.live_roots}
    if Path(candidate.manifest.plugin_root) not in live_roots:
        return make_finding(
            entry,
            "identity-mismatch",
            target=candidate.manifest.plugin_root,
            owner=candidate.manifest.plugin,
            detail="active plugin roots are now " + ", ".join(str(r) for r in sorted(live_roots)),
        )
    return None
