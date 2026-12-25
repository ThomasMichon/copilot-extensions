"""Daily multi-machine token-spend dataset compiler and shared aggregators."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections import defaultdict
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from agent_logger import sessions
from agent_logger.analytics import SESSION_ANALYTICS_VERSION, analyze_session
from agent_logger.analytics_aggregate import (
    aggregate_charters,
    aggregate_guidance,
    aggregate_model_maps,
    aggregate_tools,
    slice_session_for_window,
)
from agent_logger.analytics_archive_io import (
    select_archive_refs_wrapper_aware,
    store_is_case_insensitive,
)
from agent_logger.analytics_behavior import recompute_behavior_for_pricing
from agent_logger.analytics_pricing import (
    RateCard,
    parse_iso_timestamp,
    resolve_timezone,
)
from agent_logger.journal_chain import segment_number
from agent_logger.usage_ledger import usage_evidence_shard_number
from agent_logger.source_roots import (
    ArchiveSource,
    _optional_directory,
    _validate_session_entries,
    iter_archive_sources,
    validate_session_ref,
)
from agent_logger.sync.lock import sync_lock

DAILY_MACHINE_SCHEMA = "agent-logger.daily-machine-analytics"
DAILY_FLEET_SCHEMA = "agent-logger.daily-fleet-analytics"
DAILY_SCHEMA_VERSION = 1
CACHE_SCHEMA_VERSION = 3

_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_CONSUMED_LIVE_MEMBERS = (
    sessions.EVENTS_MEMBER,
    "workspace.yaml",
    "origin.json",
    "usage-evidence.json",
)
_CONSUMED_ARCHIVE_SIDECARS = ("workspace.yaml", "origin.json", "usage-evidence.json")


def _slugify_machine(name: str) -> str:
    slug = _SAFE_SLUG_RE.sub("__", name.strip().replace("/", "__").replace("\\", "__"))
    return slug.strip("._-") or "unknown"


def _machine_filename(name: str, all_names: Iterable[str]) -> str:
    """Return a collision-free daily filename stem that never collides with ``fleet``."""
    slug = _slugify_machine(name)
    collides = slug.lower() == "fleet" or any(
        other != name and _slugify_machine(other).lower() == slug.lower()
        for other in all_names
    )
    if collides:
        suffix = hashlib.sha256(name.encode("utf-8")).hexdigest()[:8]
        return f"machine-{slug}-{suffix}"
    return slug


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


_PAIR_CACHE_RELIABLE_CTIME = os.name != "nt"


def _stat_token(path: Path) -> str:
    try:
        st = path.stat()
        return f"{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"
    except OSError:
        return "absent"


def _index_archive_store_shards(store: Path) -> dict[str, list[tuple[int, str, str]]]:
    """Scan *store* once and map ``session_id -> [(shard_num, logical_name, stat_token)]``."""
    index: dict[str, list[tuple[int, str, str]]] = {}
    ci = store_is_case_insensitive(store)
    try:
        with os.scandir(store) as entries:
            for entry in entries:
                folded = entry.name.casefold() if ci else entry.name
                pos = folded.rfind(".usage-evidence.")
                if pos <= 0:
                    continue
                logical = folded[pos + 1 :]
                snum = usage_evidence_shard_number(logical)
                if snum is not None:
                    key = folded[:pos] if ci else entry.name[:pos]
                    index.setdefault(key, []).append((snum, logical, _stat_token(Path(entry.path))))
    except OSError:
        return {}
    return index


def _session_fingerprint(
    ref: sessions.SessionRef,
    *,
    source_layout: str | None = None,
    venue_kind: str | None = None,
    source_marker_token: str | None = None,
    archive_shard_index: dict[str, list[tuple[int, str, str]]] | None = None,
    archive_store_case_insensitive: bool | None = None,
) -> str | None:
    """Fingerprint every file and provenance input consumed by ``analyze_session``."""
    parts = [
        f"v{SESSION_ANALYTICS_VERSION}",
        ref.kind,
        f"layout={source_layout or 'unknown'}",
        f"venue={venue_kind or 'unknown'}",
    ]
    if source_marker_token is not None:
        parts.append(f"marker={source_marker_token}")
    if ref.is_archive:
        arc_tok = _stat_token(ref.path)
        if arc_tok == "absent":
            return None
        try:
            codec_name = sessions.codec_for_archive(ref.path).name
        except ValueError:
            codec_name = "unknown"
        parts.append(f"codec={codec_name}")
        parts.append(f"archive={arc_tok}")
        if ref.store is not None:
            for sidecar in _CONSUMED_ARCHIVE_SIDECARS:
                parts.append(f"{sidecar}={_stat_token(ref.store / f'{ref.id}.{sidecar}')}")
            ci = store_is_case_insensitive(ref.store) if archive_store_case_insensitive is None else archive_store_case_insensitive
            sid_key = ref.id.casefold() if ci else ref.id
            shards_map = archive_shard_index if archive_shard_index is not None else _index_archive_store_shards(ref.store)
            for _, sname, stok in sorted(shards_map.get(sid_key, [])):
                parts.append(f"{sname}={stok}")
    else:
        ev_tok = _stat_token(ref.path / sessions.EVENTS_MEMBER)
        if ev_tok == "absent":
            return None
        for member in _CONSUMED_LIVE_MEMBERS:
            parts.append(f"{member}={_stat_token(ref.path / member)}")
        rotated: list[tuple[int, str, str]] = []
        ev_shards: list[tuple[int, str, str]] = []
        try:
            for child in ref.path.iterdir():
                num = segment_number(child.name)
                if num is not None:
                    rotated.append((num, child.name, _stat_token(child)))
                    continue
                snum = usage_evidence_shard_number(child.name)
                if snum is not None:
                    ev_shards.append((snum, child.name, _stat_token(child)))
        except OSError:
            pass
        for _, name, tok in sorted(rotated):
            parts.append(f"{name}={tok}")
        for _, sname, stok in sorted(ev_shards):
            parts.append(f"{sname}={stok}")
    return "|".join(parts)


def _is_older_than_since(ref: sessions.SessionRef, since_cutoff_epoch: float | None) -> bool:
    """Metadata-only pre-filter so cloud-backed corpora do not hydrate old placeholders."""
    if since_cutoff_epoch is None:
        return False
    candidates = [ref.path] if ref.is_archive else [ref.path / sessions.EVENTS_MEMBER]
    if ref.is_archive and ref.store is not None:
        candidates.extend(ref.store / f"{ref.id}.{s}" for s in _CONSUMED_ARCHIVE_SIDECARS)
    else:
        candidates.extend(ref.path / m for m in _CONSUMED_LIVE_MEMBERS[1:])
    for cand in candidates:
        try:
            if cand.stat().st_mtime >= since_cutoff_epoch:
                return False
        except OSError:
            continue
    return True


def _load_cache(cache_path: Path, *, tz_name: str) -> dict[str, dict[str, Any]]:
    if not cache_path.is_file():
        return {}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if (
        not isinstance(data, dict)
        or data.get("version") != CACHE_SCHEMA_VERSION
        or data.get("session_schema_version") != SESSION_ANALYTICS_VERSION
        or data.get("timezone") != tz_name
    ):
        return {}
    entries = data.get("entries")
    if not isinstance(entries, dict):
        return {}
    return {str(k): v for k, v in entries.items() if isinstance(v, dict)}


def _save_cache(
    cache_path: Path, entries: dict[str, dict[str, Any]], *, tz_name: str
) -> None:
    _atomic_write_json(
        cache_path,
        {
            "version": CACHE_SCHEMA_VERSION,
            "session_schema_version": SESSION_ANALYTICS_VERSION,
            "timezone": tz_name,
            "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "entries": entries,
        },
    )


def _rate_card_signature(rate_card: RateCard | None) -> str:
    if rate_card is None:
        return "unpriced"
    payload = {
        "currency": rate_card.currency,
        "source": rate_card.source_label,
        "aiu": rate_card.nano_aiu_usd_per_aiu,
        "aliases": rate_card.aliases,
        "models": {
            k: [
                v.input_per_1m,
                v.cache_read_per_1m,
                v.cache_write_per_1m,
                v.output_per_1m,
                v.reasoning_per_1m,
                v.reasoning_included_in_output,
            ]
            for k, v in sorted(rate_card.models.items())
        },
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]


def _archive_pair_stamp(cand_refs: list[sessions.SessionRef]) -> str | None:
    """Return a rewrite-detecting stamp for *cand_refs*, or ``None`` if unreliable.

    POSIX ``st_ctime_ns`` advances on same-size in-place rewrites even when a
    writer restores ``mtime``. Windows ``st_ctime_ns`` is creation time and
    cannot detect in-place rewrites, so pair-agreement caching is disabled there.
    """
    if not _PAIR_CACHE_RELIABLE_CTIME:
        return None
    parts: list[str] = []
    for ref in cand_refs:
        tok = _stat_token(ref.path)
        if tok == "absent":
            return None
        parts.append(f"{ref.path.name}={tok}")
    return "|".join(parts)


def _iter_source_sessions_analytics(
    source: ArchiveSource,
    *,
    pair_cache: dict[str, str] | None = None,
    pair_cache_dirty: list[bool] | None = None,
) -> list[sessions.SessionRef]:
    """Discover sessions for analytics with opt-in wrapper-aware archive matching."""
    source.validate()
    live_root = _optional_directory(source.path / "session-state")
    archived_root = _optional_directory(source.path / "archived")
    if live_root is not None:
        _validate_session_entries(live_root, archived=False)
    if archived_root is not None:
        _validate_session_entries(archived_root, archived=True)

    refs: list[sessions.SessionRef] = []
    seen: set[str] = set()

    if live_root is not None:
        for ref in sessions.iter_session_refs(live_root):
            source.validate()
            validate_session_ref(ref)
            seen.add(ref.id)
            refs.append(ref)

    if archived_root is not None:
        refs.extend(
            select_archive_refs_wrapper_aware(
                archived_root,
                seen,
                source_key=source.key,
                pair_stamp=_archive_pair_stamp,
                live_case_insensitive=(
                    store_is_case_insensitive(live_root) if live_root is not None else False
                ),
                validate_source=source.validate,
                validate_ref_fn=validate_session_ref,
                pair_cache=pair_cache,
                pair_cache_dirty=pair_cache_dirty,
            )
        )
    return refs


def _discover_sources(
    *,
    corpus_root: Path | None,
    state_root: Path | None,
    machine: str | None,
    include_session_ids: set[str] | None,
    session_filter: Callable[[sessions.SessionRef], bool] | None = None,
    pair_cache: dict[str, str] | None = None,
    pair_cache_dirty: list[bool] | None = None,
) -> tuple[list[tuple[str, str, str | None, list[sessions.SessionRef]]], list[str]]:
    errors: list[str] = []
    discovered: list[tuple[str, str, str | None, list[sessions.SessionRef]]] = []

    def _filter_refs(refs: list[sessions.SessionRef]) -> list[sessions.SessionRef]:
        out_refs = refs if include_session_ids is None else [
            r for r in refs if r.id in include_session_ids
        ]
        if session_filter is not None:
            out_refs = [r for r in out_refs if session_filter(r)]
        return out_refs

    if corpus_root is not None:
        root = corpus_root.expanduser().resolve()

        def _on_error(key: str, exc: OSError | ValueError) -> None:
            if (
                machine
                and key != machine
                and _slugify_machine(key) != machine
                and not machine.startswith(f"{key}/")
            ):
                return
            errors.append(f"{key}: {exc}")

        for source in iter_archive_sources(root, on_error=_on_error):
            if machine and source.key != machine and _slugify_machine(source.key) != machine:
                continue
            try:
                refs = _filter_refs(
                    _iter_source_sessions_analytics(
                        source,
                        pair_cache=pair_cache,
                        pair_cache_dirty=pair_cache_dirty,
                    )
                )
            except Exception as exc:
                errors.append(f"{source.key}: {exc}")
                continue
            venue_kind = source.identity.venue_kind if source.identity is not None else None
            discovered.append((source.key, source.layout, venue_kind, refs))
        return discovered, errors

    if state_root is not None:
        sroot = state_root.expanduser().resolve()
        label = machine or "local"
        live_dir = (
            sroot / sessions.SESSION_STATE_SUBDIR
            if (sroot / sessions.SESSION_STATE_SUBDIR).is_dir()
            else sroot
        )
        archived_dir = sroot / "archived" if (sroot / "archived").is_dir() else None
        state_refs: list[sessions.SessionRef] = list(sessions.iter_session_refs(live_dir))
        if archived_dir is not None:
            state_refs.extend(
                select_archive_refs_wrapper_aware(
                    archived_dir,
                    {r.id for r in state_refs},
                    source_key=label,
                    pair_stamp=_archive_pair_stamp,
                    live_case_insensitive=store_is_case_insensitive(live_dir),
                    pair_cache=pair_cache,
                    pair_cache_dirty=pair_cache_dirty,
                )
            )
        discovered.append((label, "state-root", "machine", _filter_refs(state_refs)))
        return discovered, errors

    raise ValueError("either corpus_root or state_root must be provided")


def _price_session_for_index(
    doc: dict[str, Any], *, rate_card: RateCard | None
) -> dict[str, Any]:
    """Return compact index entry with *rate_card* applied to usage and ``by_day``."""
    active_ms = float((doc.get("turns") or {}).get("active_duration_ms") or 0.0)
    by_model, totals = aggregate_model_maps(
        [(doc.get("usage") or {}).get("by_model") or {}],
        rate_card=rate_card,
        active_duration_ms=active_ms,
    )
    priced_by_day: dict[str, dict[str, Any]] = {}
    for day, dslice in (doc.get("by_day") or {}).items():
        d_bm, d_tot = aggregate_model_maps(
            [dslice.get("by_model") or {}],
            rate_card=rate_card,
            active_duration_ms=float(dslice.get("active_duration_ms") or 0.0),
        )
        priced_by_day[day] = {**dslice, "totals": d_tot, "by_model": d_bm}

    return {
        "session_id": doc["session_id"],
        "machine": doc["machine"],
        "repository": doc.get("repository"),
        "branch": doc.get("branch"),
        "worktree_id": doc.get("worktree_id"),
        "started_at": doc.get("started_at"),
        "ended_at": doc.get("ended_at"),
        "start_day": doc.get("start_day"),
        "accounting_source": doc.get("accounting_source"),
        "provenance": doc.get("provenance"),
        "limits": doc.get("limits"),
        "turns": doc.get("turns"),
        "usage": {"totals": totals, "by_model": by_model},
        "by_day": priced_by_day,
        "guidance": doc.get("guidance"),
        "tools": doc.get("tools"),
        "subagents": doc.get("subagents"),
        "health": doc.get("health"),
        "behavior": recompute_behavior_for_pricing(
            doc.get("behavior"),
            total_tokens=int(totals.get("total_tokens") or 0),
            cost_usd=totals.get("cost_usd"),
        ),
    }


def _load_existing_index(out: Path) -> tuple[list[dict[str, Any]], str | None]:
    idx_path = out / "rollups" / "sessions-index.json"
    if not idx_path.is_file():
        return [], None
    try:
        data = json.loads(idx_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return [], None
    rows = data.get("sessions")
    tz_val = data.get("timezone")
    return (
        [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else [],
        str(tz_val) if isinstance(tz_val, str) else None,
    )


def compile_daily_analytics(
    *,
    out_dir: Path,
    corpus_root: Path | None = None,
    state_root: Path | None = None,
    machine: str | None = None,
    since: str | None = None,
    until: str | None = None,
    rate_card: RateCard | None = None,
    tz_name: str | None = None,
    use_cache: bool = True,
    include_session_ids: set[str] | None = None,
    session_filter: Callable[[sessions.SessionRef], bool] | None = None,
) -> dict[str, Any]:
    """Compile daily per-machine and fleet JSON datasets plus rollups.

    Transcript parsing runs outside the publication lock; the read-merge-write
    phase is serialized via ``.cache/publish.lock`` so concurrent single-machine
    compiles never overwrite each other's shared index or fleet datasets.
    """
    effective_tz = tz_name or "UTC"
    resolve_timezone(effective_tz)
    out = out_dir.expanduser().resolve()
    cache_path = out / ".cache" / "session-fingerprints.json"
    state_path = out / ".cache" / "compile-state.json"
    lock_path = out / ".cache" / "publish.lock"
    cache_entries = _load_cache(cache_path, tz_name=effective_tz) if use_cache else {}
    updated_cache_entries: dict[str, dict[str, Any]] = {}
    pair_cache: dict[str, str] = {
        k: str(v["choice"])
        for k, v in cache_entries.items()
        if k.startswith("pair::") and isinstance(v, dict) and isinstance(v.get("choice"), str)
    }
    pair_cache_dirty: list[bool] = []

    sources, errors = _discover_sources(
        corpus_root=corpus_root,
        state_root=state_root,
        machine=machine,
        include_session_ids=include_session_ids,
        session_filter=session_filter,
        pair_cache=pair_cache if use_cache else None,
        pair_cache_dirty=pair_cache_dirty,
    )
    for pkey, pval in pair_cache.items():
        if pair_cache_dirty:
            updated_cache_entries[pkey] = {"choice": pval}
    scanned_machines = {source_key for source_key, _, _, _ in sources}
    if machine and not errors:
        scanned_machines.add(machine)

    scanned_docs: list[dict[str, Any]] = []
    failed_session_keys: set[tuple[str, str]] = set()
    consumed_fps: dict[str, str] = {}
    cache_hits = 0
    cache_misses = 0
    skipped_pre_since = 0
    changed_days: set[str] = set()
    cache_dirty = bool(pair_cache_dirty)

    since_cutoff_epoch: float | None = None
    if since:
        sdt = parse_iso_timestamp(f"{since}T00:00:00Z")
        if sdt is not None:
            since_cutoff_epoch = (sdt - timedelta(days=2)).timestamp()

    store_shard_indexes: dict[Path, tuple[bool, dict[str, list[tuple[int, str, str]]]]] = {}
    for source_key, source_layout, venue_kind, refs in sources:
        for ref in refs:
            cache_key = f"{source_key}::{ref.id}::{since or 'all'}"
            store_ci: bool | None = None
            shard_index: dict[str, list[tuple[int, str, str]]] | None = None
            if ref.is_archive and ref.store is not None:
                if ref.store not in store_shard_indexes:
                    store_shard_indexes[ref.store] = (store_is_case_insensitive(ref.store), _index_archive_store_shards(ref.store))
                store_ci, shard_index = store_shard_indexes[ref.store]
            fp = _session_fingerprint(
                ref, source_layout=source_layout, venue_kind=venue_kind,
                archive_shard_index=shard_index, archive_store_case_insensitive=store_ci,
            )
            cached = cache_entries.get(cache_key) if fp and use_cache else None
            if (
                isinstance(cached, dict)
                and cached.get("fingerprint") == fp
                and isinstance(cached.get("doc"), dict)
            ):
                doc = cached["doc"]
                cache_hits += 1
            elif _is_older_than_since(ref, since_cutoff_epoch):
                skipped_pre_since += 1
                continue
            else:
                try:
                    doc = analyze_session(
                        ref,
                        machine=source_key,
                        rate_card=None,
                        tz_name=effective_tz,
                        since_cutoff_epoch=since_cutoff_epoch,
                        source_layout=source_layout,
                        venue_kind=venue_kind,
                    )
                    cache_misses += 1
                    cache_dirty = True
                    changed_days.update(doc.get("by_day") or {})
                    if isinstance(cached, dict) and isinstance(cached.get("doc"), dict):
                        changed_days.update(cached["doc"].get("by_day") or {})
                    if fp:
                        updated_cache_entries[cache_key] = {"fingerprint": fp, "doc": doc}
                except Exception as exc:
                    errors.append(f"{source_key}/{ref.id}: {exc}")
                    failed_session_keys.add((source_key, ref.id))
                    continue
            if fp:
                consumed_fps[cache_key] = fp
            scanned_docs.append(doc)

    # Serialize shared-output read/merge/publish outside transcript parsing.
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with sync_lock(lock_path, timeout=30) as acquired:
        if not acquired:
            raise TimeoutError(f"analytics publish lock busy: {lock_path}")
        return _publish_compiled_analytics(
            out=out,
            cache_path=cache_path,
            state_path=state_path,
            effective_tz=effective_tz,
            since=since,
            until=until,
            rate_card=rate_card,
            use_cache=use_cache,
            sources_count=len(sources),
            scanned_machines=scanned_machines,
            scanned_docs=scanned_docs,
            failed_session_keys=failed_session_keys,
            consumed_fps=consumed_fps,
            updated_cache_entries=updated_cache_entries,
            changed_days=changed_days,
            cache_dirty=cache_dirty,
            cache_hits=cache_hits,
            cache_misses=cache_misses,
            skipped_pre_since=skipped_pre_since,
            errors=errors,
        )


def _publish_compiled_analytics(
    *,
    out: Path,
    cache_path: Path,
    state_path: Path,
    effective_tz: str,
    since: str | None,
    until: str | None,
    rate_card: RateCard | None,
    use_cache: bool,
    sources_count: int,
    scanned_machines: set[str],
    scanned_docs: list[dict[str, Any]],
    failed_session_keys: set[tuple[str, str]],
    consumed_fps: dict[str, str],
    updated_cache_entries: dict[str, dict[str, Any]],
    changed_days: set[str],
    cache_dirty: bool,
    cache_hits: int,
    cache_misses: int,
    skipped_pre_since: int,
    errors: list[str],
) -> dict[str, Any]:
    existing_index, existing_tz = _load_existing_index(out)
    raw_preserved = [
        d
        for d in existing_index
        if str(d.get("machine") or "") not in scanned_machines
        or (str(d.get("machine") or ""), str(d.get("session_id") or "")) in failed_session_keys
    ]
    if raw_preserved and existing_tz and existing_tz != effective_tz:
        raise ValueError(
            f"cannot merge timezone {effective_tz!r} into shared index compiled with "
            f"{existing_tz!r}; recompile full corpus with --tz {effective_tz}"
        )
    preserved_docs = (
        [_price_session_for_index(d, rate_card=rate_card) for d in raw_preserved]
        if rate_card is not None
        else raw_preserved
    )
    priced_scanned = [_price_session_for_index(d, rate_card=rate_card) for d in scanned_docs]
    all_index_docs = preserved_docs + priced_scanned

    fp_digest = hashlib.sha256(
        json.dumps(consumed_fps, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()[:16]
    compile_sig = {
        "tz": effective_tz,
        "since": since,
        "until": until,
        "rate_card": _rate_card_signature(rate_card),
        "fingerprint_digest": fp_digest,
        "index_keys": sorted(f"{d['machine']}::{d['session_id']}" for d in all_index_docs),
    }
    prev_state: dict[str, Any] = {}
    if state_path.is_file():
        try:
            prev_state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            prev_state = {}

    window_docs: list[dict[str, Any]] = []
    day_machine_slices: dict[str, dict[str, list[tuple[dict[str, Any], dict[str, Any]]]]] = (
        defaultdict(lambda: defaultdict(list))
    )
    for doc in all_index_docs:
        by_day = doc.get("by_day") or {}
        for day, dslice in by_day.items():
            if day == "unknown":
                continue
            if since and day < since:
                continue
            if until and day > until:
                continue
            day_machine_slices[day][str(doc["machine"])].append((doc, dslice))
        projected = slice_session_for_window(doc, since=since, until=until)
        if projected is not None:
            window_docs.append(projected)

    expected_rollups = (
        "models.json",
        "guidance.json",
        "tools.json",
        "charters.json",
        "sessions-index.json",
    )
    expected_daily_rel: set[str] = set()
    for day, mmap in day_machine_slices.items():
        expected_daily_rel.add(f"daily/{day}/fleet.json")
        day_machines = list(mmap.keys())
        for mname in day_machines:
            expected_daily_rel.add(f"daily/{day}/{_machine_filename(mname, day_machines)}.json")

    all_outputs_present = all(
        (out / "rollups" / name).is_file() for name in expected_rollups
    ) and all((out / rel).is_file() for rel in expected_daily_rel)

    prev_daily_rel = set(prev_state.get("published_daily_files") or [])
    obsolete_daily_rel = prev_daily_rel - expected_daily_rel
    full_rewrite_needed = (
        not all_outputs_present
        or bool(obsolete_daily_rel)
        or prev_state.get("compile_sig") != compile_sig
        or not use_cache
    )

    if not cache_dirty and not full_rewrite_needed:
        _, rollup_totals = aggregate_model_maps(
            [(d.get("usage") or {}).get("by_model") or {} for d in window_docs],
            rate_card=rate_card,
            active_duration_ms=sum(
                float((d.get("turns") or {}).get("active_duration_ms") or 0.0)
                for d in window_docs
            ),
        )
        return {
            "out_dir": str(out),
            "timezone": effective_tz,
            "since": since,
            "until": until,
            "sources_scanned": sources_count,
            "sessions_scanned": len(scanned_docs),
            "sessions_included": len(window_docs),
            "sessions_skipped_pre_since": skipped_pre_since,
            "cache_hits": cache_hits,
            "cache_misses": cache_misses,
            "files_written": 0,
            "days_written": [],
            "totals": rollup_totals,
            "errors": errors,
        }

    files_written = 0
    # Reconcile obsolete daily files whose sessions were removed or moved.
    for rel in sorted(obsolete_daily_rel):
        stale = out / rel
        if stale.is_file():
            stale.unlink(missing_ok=True)
            files_written += 1

    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    days_written: list[str] = []
    daily_guidance_trend: list[dict[str, Any]] = []

    for day in sorted(day_machine_slices):
        day_dir = out / "daily" / day
        write_day = (
            full_rewrite_needed
            or day in changed_days
            or not (day_dir / "fleet.json").is_file()
        )
        fleet_model_maps: list[dict[str, dict[str, Any]]] = []
        fleet_docs: list[dict[str, Any]] = []
        fleet_day_guidance_pairs: list[tuple[dict[str, Any], int]] = []
        fleet_machine_summaries: dict[str, dict[str, Any]] = {}
        fleet_turns = fleet_tools = fleet_fails = 0
        fleet_active_ms = 0.0

        for mname in sorted(day_machine_slices[day]):
            pairs = day_machine_slices[day][mname]
            m_model_maps = [dslice.get("by_model") or {} for _, dslice in pairs]
            m_turns = sum(int(dslice.get("turns") or 0) for _, dslice in pairs)
            m_tools = sum(int(dslice.get("tool_calls") or 0) for _, dslice in pairs)
            m_fails = sum(int(dslice.get("tool_failures") or 0) for _, dslice in pairs)
            m_active_ms = sum(
                float(dslice.get("active_duration_ms") or 0.0) for _, dslice in pairs
            )
            m_docs = [doc for doc, _ in pairs]
            m_day_guidance = [
                (
                    dslice.get("guidance") or {},
                    int((dslice.get("totals") or {}).get("total_tokens") or 0),
                )
                for _, dslice in pairs
            ]
            by_model, totals = aggregate_model_maps(
                m_model_maps, rate_card=rate_card, active_duration_ms=m_active_ms
            )
            guidance = aggregate_guidance(m_docs, day_guidance_overrides=m_day_guidance)

            m_file = day_dir / f"{_machine_filename(mname, day_machine_slices[day].keys())}.json"
            if write_day and (
                mname in scanned_machines or full_rewrite_needed or not m_file.is_file()
            ):
                session_rows = []
                for doc, dslice in pairs:
                    sm_by_model, sm_totals = aggregate_model_maps(
                        [dslice.get("by_model") or {}],
                        rate_card=rate_card,
                        active_duration_ms=float(dslice.get("active_duration_ms") or 0.0),
                    )
                    session_rows.append({
                        "session_id": doc["session_id"],
                        "repository": doc.get("repository"),
                        "worktree_id": doc.get("worktree_id"),
                        "started_at": doc.get("started_at"),
                        "turns": int(dslice.get("turns") or 0),
                        "tool_calls": int(dslice.get("tool_calls") or 0),
                        "tool_failures": int(dslice.get("tool_failures") or 0),
                        "active_duration_ms": float(dslice.get("active_duration_ms") or 0.0),
                        "totals": sm_totals,
                        "by_model": sm_by_model,
                        "likely_stuck": bool((doc.get("health") or {}).get("likely_stuck")),
                    })
                _atomic_write_json(
                    m_file,
                    {
                        "schema": DAILY_MACHINE_SCHEMA,
                        "version": DAILY_SCHEMA_VERSION,
                        "day": day,
                        "machine": mname,
                        "timezone": effective_tz,
                        "generated_at": generated_at,
                        "rate_card": rate_card.source_label if rate_card else None,
                        "session_count": len(pairs),
                        "turns": m_turns,
                        "tool_calls": m_tools,
                        "tool_failures": m_fails,
                        "active_duration_ms": round(m_active_ms, 2),
                        "totals": totals,
                        "by_model": by_model,
                        "guidance": guidance,
                        "sessions": session_rows,
                    },
                )
                files_written += 1

            fleet_model_maps.extend(m_model_maps)
            fleet_docs.extend(m_docs)
            fleet_day_guidance_pairs.extend(m_day_guidance)
            fleet_turns += m_turns
            fleet_tools += m_tools
            fleet_fails += m_fails
            fleet_active_ms += m_active_ms
            fleet_machine_summaries[mname] = {
                "session_count": len(pairs),
                "turns": m_turns,
                "tool_calls": m_tools,
                "tool_failures": m_fails,
                "active_duration_ms": round(m_active_ms, 2),
                "totals": totals,
            }

        fleet_by_model, fleet_totals = aggregate_model_maps(
            fleet_model_maps, rate_card=rate_card, active_duration_ms=fleet_active_ms
        )
        fleet_guidance = aggregate_guidance(
            fleet_docs, day_guidance_overrides=fleet_day_guidance_pairs
        )
        if write_day:
            _atomic_write_json(
                day_dir / "fleet.json",
                {
                    "schema": DAILY_FLEET_SCHEMA,
                    "version": DAILY_SCHEMA_VERSION,
                    "day": day,
                    "timezone": effective_tz,
                    "generated_at": generated_at,
                    "rate_card": rate_card.source_label if rate_card else None,
                    "machine_count": len(fleet_machine_summaries),
                    "session_count": len(fleet_docs),
                    "turns": fleet_turns,
                    "tool_calls": fleet_tools,
                    "tool_failures": fleet_fails,
                    "active_duration_ms": round(fleet_active_ms, 2),
                    "totals": fleet_totals,
                    "by_model": fleet_by_model,
                    "by_machine": fleet_machine_summaries,
                    "guidance": fleet_guidance,
                },
            )
            files_written += 1
            days_written.append(day)

        daily_guidance_trend.append({
            "day": day,
            "sessions": len(fleet_docs),
            "total_tokens": fleet_totals["total_tokens"],
            "cost_usd": fleet_totals["cost_usd"],
            "median_first_turn_input_tokens": fleet_guidance["median_first_turn_input_tokens"],
            "median_tool_token_count": fleet_guidance["median_tool_token_count"],
            "median_available_tool_count": fleet_guidance["median_available_tool_count"],
        })

    rollups_dir = out / "rollups"
    all_active_ms = sum(
        float((d.get("turns") or {}).get("active_duration_ms") or 0.0) for d in window_docs
    )
    rollup_by_model, rollup_totals = aggregate_model_maps(
        [(d.get("usage") or {}).get("by_model") or {} for d in window_docs],
        rate_card=rate_card,
        active_duration_ms=all_active_ms,
    )
    rollup_guidance = aggregate_guidance(window_docs)
    rollup_guidance["daily_trend"] = daily_guidance_trend
    rollup_tools = aggregate_tools(window_docs)
    rollup_charters = aggregate_charters(window_docs, rate_card=rate_card)

    for fname, body in (
        (
            "models.json",
            {
                "generated_at": generated_at,
                "timezone": effective_tz,
                "since": since,
                "until": until,
                "totals": rollup_totals,
                "by_model": rollup_by_model,
            },
        ),
        (
            "guidance.json",
            {"generated_at": generated_at, "since": since, "until": until, **rollup_guidance},
        ),
        (
            "tools.json",
            {"generated_at": generated_at, "since": since, "until": until, **rollup_tools},
        ),
        (
            "charters.json",
            {
                "generated_at": generated_at,
                "since": since,
                "until": until,
                "charter_count": len(rollup_charters),
                "charters": rollup_charters,
            },
        ),
        (
            "sessions-index.json",
            {
                "schema": "agent-logger.sessions-analytics-index",
                "version": DAILY_SCHEMA_VERSION,
                "generated_at": generated_at,
                "timezone": effective_tz,
                "rate_card": rate_card.source_label if rate_card else None,
                "session_count": len(all_index_docs),
                "sessions": all_index_docs,
            },
        ),
    ):
        _atomic_write_json(rollups_dir / fname, body)
        files_written += 1

    # Commit cache and compile state ONLY after all derived outputs succeed.
    if updated_cache_entries and use_cache:
        merged_cache = _load_cache(cache_path, tz_name=effective_tz)
        merged_cache.update(updated_cache_entries)
        _save_cache(cache_path, merged_cache, tz_name=effective_tz)
        files_written += 1

    _atomic_write_json(
        state_path,
        {
            "compile_sig": compile_sig,
            "published_daily_files": sorted(expected_daily_rel),
            "updated_at": generated_at,
        },
    )
    files_written += 1

    return {
        "out_dir": str(out),
        "timezone": effective_tz,
        "since": since,
        "until": until,
        "sources_scanned": sources_count,
        "sessions_scanned": len(scanned_docs),
        "sessions_included": len(window_docs),
        "sessions_skipped_pre_since": skipped_pre_since,
        "cache_hits": cache_hits,
        "cache_misses": cache_misses,
        "files_written": files_written,
        "days_written": days_written,
        "totals": rollup_totals,
        "errors": errors,
    }
