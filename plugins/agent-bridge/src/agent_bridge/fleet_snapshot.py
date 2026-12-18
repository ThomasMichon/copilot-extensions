"""Programmatic, zero-agent fleet snapshot assembler for decision routing."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from .events import EventLog, is_nested_event_data

if TYPE_CHECKING:
    from fastapi import FastAPI

log = logging.getLogger("agent-bridge")

_WAVE1_TITLE_CHARS = 140
_WAVE1_SUMMARY_CHARS = 160
_WAVE1_USER_CHARS = 180
_WAVE1_ASSISTANT_CHARS = 240
_WAVE2_USER_CHARS = 600
_WAVE2_ASSISTANT_CHARS = 900
_LARGE_FLEET_EXCERPT_CUTOFF = 90
_DORMANT_AGE_S = 86_400.0


def truncate_text(text: str | None, max_chars: int) -> str:
    """Trim whitespace and cap string length with an ASCII ellipsis."""
    if not text:
        return ""
    compact = " ".join(str(text).split())
    if len(compact) <= max_chars:
        return compact
    if max_chars <= 3:
        return compact[:max_chars]
    return compact[: max_chars - 3].rstrip() + "..."


def truncate_head_tail(text: str | None, max_chars: int) -> str:
    """Preserve opening context AND closing question/offer when truncating."""
    if not text:
        return ""
    compact = " ".join(str(text).split())
    if len(compact) <= max_chars:
        return compact
    if max_chars < 24:
        return truncate_text(compact, max_chars)
    head_len = max_chars // 3
    tail_len = max_chars - head_len - 5
    return f"{compact[:head_len].rstrip()} ... {compact[-tail_len:].lstrip()}"


@dataclass
class SnapshotEnrichment:
    """Optional external read-only context folded into a fleet snapshot."""

    active_holds: list[str] = field(default_factory=list)
    domain_glossary: dict[str, str] = field(default_factory=dict)
    effort_intents: dict[str, str] = field(default_factory=dict)
    worktree_notes: dict[str, str] = field(default_factory=dict)


class SnapshotEnricher(Protocol):
    """Pluggable read-only enrichment hook for FleetSnapshotProvider."""

    def load(self) -> SnapshotEnrichment: ...


@dataclass
class WorktreeSnapshotItem:
    """Compact programmatic summary of one known worktree/agent."""

    worktree_id: str
    short_id: str
    repo: str = ""
    machine: str = ""
    spoke_id: str = ""
    state: str = "idle"
    title: str = ""
    summary: str = ""
    effort: str = ""
    effort_intent: str = ""
    recent_activity: str = ""
    recent_delegations: list[str] = field(default_factory=list)
    open_prs: list[str] = field(default_factory=list)
    holds: list[str] = field(default_factory=list)
    pending_question: str = ""
    last_user_prompt: str = ""
    last_assistant_message: str = ""
    last_turn_age_s: float | None = None
    extra_note: str = ""

    def to_wave1_dict(self, *, include_excerpts: bool = True) -> dict[str, Any]:
        """Compact representation sized for Wave 1 (all worktrees)."""
        out: dict[str, Any] = {
            "id": self.short_id,
            "worktree_id": self.worktree_id,
            "machine": self.machine,
            "state": self.state,
            "title": truncate_text(self.title, _WAVE1_TITLE_CHARS),
        }
        if self.repo:
            out["repo"] = self.repo
        if self.effort:
            out["effort"] = self.effort
        if self.effort_intent:
            out["effort_intent"] = truncate_text(self.effort_intent, 140)
        if self.summary:
            out["summary"] = truncate_text(self.summary, _WAVE1_SUMMARY_CHARS)
        if self.recent_activity:
            out["activity"] = truncate_text(self.recent_activity, 120)
        if self.open_prs:
            out["open_prs"] = self.open_prs[:3]
        if self.holds:
            out["holds"] = self.holds[:3]
        if self.pending_question:
            out["pending_question"] = truncate_text(self.pending_question, 160)
        if self.recent_delegations:
            out["delegations"] = [truncate_text(d, 100) for d in self.recent_delegations[:2]]
        if self.extra_note:
            out["note"] = truncate_text(self.extra_note, 140)
        if self.last_turn_age_s is not None:
            out["last_turn_age_s"] = round(self.last_turn_age_s, 1)
        if include_excerpts:
            if self.last_user_prompt:
                out["last_user_prompt"] = truncate_text(self.last_user_prompt, _WAVE1_USER_CHARS)
            if self.last_assistant_message:
                out["last_assistant_message"] = truncate_head_tail(
                    self.last_assistant_message,
                    _WAVE1_ASSISTANT_CHARS,
                )
        return out

    def to_wave2_dict(self) -> dict[str, Any]:
        """Expanded representation for Wave 2 finalist head-to-head comparison."""
        out = self.to_wave1_dict(include_excerpts=False)
        if self.summary:
            out["summary"] = truncate_text(self.summary, 320)
        if self.effort_intent:
            out["effort_intent"] = truncate_text(self.effort_intent, 280)
        if self.last_user_prompt:
            out["last_user_prompt"] = truncate_text(self.last_user_prompt, _WAVE2_USER_CHARS)
        if self.last_assistant_message:
            out["last_assistant_message"] = truncate_head_tail(
                self.last_assistant_message,
                _WAVE2_ASSISTANT_CHARS,
            )
        return out


@dataclass
class FleetSnapshot:
    """Freshness-stamped, read-only fleet snapshot fed to decision models."""

    snapshot_at: float
    snapshot_age_s: float
    source: str
    inventory_freshness: str = "fresh"
    inventory_complete: bool = True
    spoke_health: dict[str, str] = field(default_factory=dict)
    active_holds: list[str] = field(default_factory=list)
    domain_glossary: dict[str, str] = field(default_factory=dict)
    agents: list[WorktreeSnapshotItem] = field(default_factory=list)

    def to_dict(self, *, detail: str = "wave1") -> dict[str, Any]:
        large_fleet = len(self.agents) > _LARGE_FLEET_EXCERPT_CUTOFF
        rendered: list[dict[str, Any]] = []
        for item in self.agents:
            if detail == "wave2":
                rendered.append(item.to_wave2_dict())
            else:
                include_excerpts = not (
                    large_fleet
                    and item.last_turn_age_s is not None
                    and item.last_turn_age_s > _DORMANT_AGE_S
                )
                rendered.append(item.to_wave1_dict(include_excerpts=include_excerpts))
        return {
            "snapshot_at": self.snapshot_at,
            "snapshot_age_s": round(self.snapshot_age_s, 2),
            "source": self.source,
            "inventory_freshness": self.inventory_freshness,
            "inventory_complete": self.inventory_complete,
            "spoke_health": dict(self.spoke_health),
            "active_holds": list(self.active_holds),
            "domain_glossary": dict(self.domain_glossary),
            "agent_count": len(rendered),
            "agents": rendered,
        }


_ASSISTANT_EVENTS = frozenset({"agent_message", "assistant_message", "message", "turn_complete"})
_USER_EVENTS = frozenset({"user_message", "prompt"})


def extract_turn_excerpts_from_log(
    event_log: EventLog,
    *,
    now: float | None = None,
) -> tuple[str, str, float | None]:
    """Scan a bounded EventLog tail for (last_user_prompt, last_assistant_message, age_s).

    Uses ``EventLog.snapshot_window(after=None, limit=120)`` to avoid copying
    full history, ignores nested sub-agent events via ``is_nested_event_data``,
    and assembles consecutive assistant chunks from the latest root turn.
    """
    current = now if now is not None else time.time()
    _, _, tail = event_log.snapshot_window(after=None, limit=120)
    last_user = ""
    assistant_chunks: list[str] = []
    collecting_assistant = True
    last_ts: float | None = None

    for evt in reversed(tail):
        data = evt.data if isinstance(evt.data, dict) else {}
        if is_nested_event_data(data):
            continue
        if last_ts is None and evt.timestamp:
            last_ts = float(evt.timestamp)
        if evt.event in _ASSISTANT_EVENTS:
            if collecting_assistant:
                text = data.get("text") or data.get("content") or data.get("message")
                if isinstance(text, str) and text:
                    assistant_chunks.append(text)
                    if evt.timestamp:
                        last_ts = max(last_ts or 0.0, float(evt.timestamp))
        elif evt.event in _USER_EVENTS:
            if assistant_chunks:
                collecting_assistant = False
            if not last_user:
                text = data.get("relay_body") or data.get("content") or data.get("text")
                if isinstance(text, str) and text.strip():
                    last_user = text.strip()
            if not collecting_assistant and last_user:
                break
        elif evt.event in ("turn_start", "turn_started") and assistant_chunks:
            collecting_assistant = False

    last_assistant = "".join(reversed(assistant_chunks)).strip()
    age_s = max(0.0, current - last_ts) if last_ts is not None else None
    return last_user, last_assistant, age_s


def load_enrichment_file(path: Path) -> SnapshotEnrichment:
    """Best-effort read of a JSON enrichment file (never raises on bad/missing file)."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return SnapshotEnrichment()
    if not isinstance(raw, dict):
        return SnapshotEnrichment()
    raw_holds = raw.get("active_holds")
    holds = (
        [str(h) for h in raw_holds if isinstance(h, str) and h.strip()]
        if isinstance(raw_holds, list)
        else []
    )
    glossary = (
        {
            str(k): str(v)
            for k, v in (raw.get("domain_glossary") or {}).items()
            if isinstance(k, str) and isinstance(v, str)
        }
        if isinstance(raw.get("domain_glossary"), dict)
        else {}
    )
    intents = (
        {
            str(k): str(v)
            for k, v in (raw.get("effort_intents") or {}).items()
            if isinstance(k, str) and isinstance(v, str)
        }
        if isinstance(raw.get("effort_intents"), dict)
        else {}
    )
    notes = (
        {
            str(k): str(v)
            for k, v in (raw.get("worktree_notes") or {}).items()
            if isinstance(k, str) and isinstance(v, str)
        }
        if isinstance(raw.get("worktree_notes"), dict)
        else {}
    )
    return SnapshotEnrichment(
        active_holds=holds,
        domain_glossary=glossary,
        effort_intents=intents,
        worktree_notes=notes,
    )


class FleetSnapshotProvider:
    """Assembles bounded FleetSnapshot projections from live agent-bridge state."""

    def __init__(
        self,
        *,
        enrichment_files: list[str] | None = None,
        enrichers: list[SnapshotEnricher] | None = None,
    ) -> None:
        self._enrichment_files = [Path(p).expanduser() for p in (enrichment_files or []) if p]
        self._enrichers: list[SnapshotEnricher] = list(enrichers or [])

    def _collect_enrichment(self) -> SnapshotEnrichment:
        merged = SnapshotEnrichment()
        sources = [load_enrichment_file(p) for p in self._enrichment_files]
        for hook in self._enrichers:
            try:
                sources.append(hook.load())
            except Exception:
                log.debug("Snapshot enricher failed", exc_info=True)
        seen_holds: set[str] = set()
        for src in sources:
            for hold in src.active_holds:
                if hold not in seen_holds:
                    seen_holds.add(hold)
                    merged.active_holds.append(hold)
            merged.domain_glossary.update(src.domain_glossary)
            merged.effort_intents.update(src.effort_intents)
            merged.worktree_notes.update(src.worktree_notes)
        return merged

    def build_from_app(
        self,
        app: FastAPI,
        *,
        now: float | None = None,
        max_age_s: float = 120.0,
    ) -> FleetSnapshot:
        """Assemble a snapshot purely programmatically from FastAPI app.state."""
        current = now if now is not None else time.time()
        enrichment = self._collect_enrichment()
        items_by_id: dict[str, WorktreeSnapshotItem] = {}
        spoke_health: dict[str, str] = {}
        source = "agent-bridge-local"
        source_freshness: list[str] = []
        source_complete: list[bool] = []
        collisions: list[str] = []
        snapshot_age = 0.0

        # 1. Optional federated hub store (when running in hub mode)
        hub_store = getattr(app.state, "federation_store", None)
        if hub_store is not None and hasattr(hub_store, "list_spokes"):
            source = "agent-bridge-hub"
            spokes = hub_store.list_spokes()
            hub_freshness_list: list[str] = []
            hub_all_ready = bool(spokes)
            for spoke in spokes:
                sid = str(spoke.get("spoke_id") or "")
                spoke_st = str(spoke.get("status") or "unknown")
                if sid:
                    spoke_health[sid] = spoke_st
                snap_ts = spoke.get("last_snapshot_at")
                snap_received = (
                    isinstance(snap_ts, (int, float))
                    if "last_snapshot_at" in spoke
                    else bool(spoke.get("snapshot_received", False))
                )
                if spoke_st != "connected":
                    hub_all_ready = False
                    hub_freshness_list.append("stale")
                elif not snap_received:
                    hub_all_ready = False
                    hub_freshness_list.append("unknown")
                elif "collection_completeness" in spoke and (
                    not isinstance(collections := spoke["collection_completeness"], dict)
                    or collections.get("worktrees") != "complete"
                ):
                    hub_all_ready = False
                    hub_freshness_list.append("stale")
                elif isinstance(snap_ts, (int, float)):
                    spoke_age = max(0.0, current - float(snap_ts))
                    snapshot_age = max(snapshot_age, spoke_age)
                    if spoke_age > max_age_s:
                        hub_all_ready = False
                        hub_freshness_list.append("stale")
                    else:
                        hub_freshness_list.append("fresh")
                else:
                    hub_freshness_list.append("fresh")
            hub_rank = {"unavailable": 3, "unknown": 2, "stale": 1, "fresh": 0}
            source_complete.append(hub_all_ready)
            source_freshness.append(
                max(hub_freshness_list, key=lambda f: hub_rank.get(f, 2))
                if hub_freshness_list
                else "unknown"
            )
            if hasattr(hub_store, "list_worktrees"):
                for raw_wt in hub_store.list_worktrees():
                    self._merge_worktree_dict(items_by_id, raw_wt, collisions=collisions)

        # 2. Local cached worktree discovery (non-blocking warm + conservative metadata)
        wt_cache = getattr(app.state, "worktree_discovery_cache", None)
        resolver = getattr(app.state, "resolver", None)
        if getattr(resolver, "repository_inventory_unavailable", False):
            source_complete.append(False)
            source_freshness.append("unavailable")
        if wt_cache is not None:
            warm_fn = getattr(wt_cache, "warm_if_stale", None)
            if callable(warm_fn):
                try:
                    warm_fn()
                except Exception:
                    log.debug("Background worktree warm skipped", exc_info=True)
            source_projects: dict[str, str] = {}
            effective_resolver = getattr(wt_cache, "_resolver", None) or resolver
            if effective_resolver is not None:
                from .routes.worktree_refresh import worktree_sources

                for src_name, src_cfg in worktree_sources(effective_resolver).items():
                    proj = str(getattr(src_cfg, "project", None) or "").strip()
                    if proj:
                        source_projects[str(src_name)] = proj
            raw_cache = getattr(wt_cache, "_cache", None)
            if isinstance(raw_cache, dict):
                for cache_key, entries in raw_cache.items():
                    cache_key_str = str(cache_key) if cache_key else ""
                    for entry in entries or []:
                        raw = (
                            entry.model_dump()
                            if hasattr(entry, "model_dump")
                            else (dict(entry) if isinstance(entry, dict) else vars(entry))
                        )
                        source_key = str(raw.get("agent_name") or cache_key_str).strip()
                        resolved_repo = source_projects.get(source_key) or source_projects.get(
                            cache_key_str
                        )
                        if resolved_repo is None:
                            resolved_repo = cache_key_str if effective_resolver is None else ""
                        self._merge_worktree_dict(
                            items_by_id,
                            raw,
                            default_repo=resolved_repo,
                            collisions=collisions,
                        )
            refresh = getattr(wt_cache, "_refresh", None)
            meta_fn = getattr(refresh, "metadata", None)
            if callable(meta_fn):
                meta = meta_fn(max_age=max_age_s)
                if isinstance(meta, dict):
                    local_fresh = str(meta.get("freshness") or "unknown")
                    local_complete = str(meta.get("completeness") or "unknown") == "complete"
                    source_freshness.append(local_fresh)
                    source_complete.append(local_complete)
                    ages = [
                        float(src_info["age_seconds"])
                        for src_info in (meta.get("sources") or {}).values()
                        if isinstance(src_info, dict)
                        and isinstance(src_info.get("age_seconds"), (int, float))
                    ]
                    if ages:
                        snapshot_age = max(snapshot_age, max(ages))
                    elif local_fresh != "fresh":
                        snapshot_age = max(snapshot_age, max_age_s + 1.0)
            else:
                last_done = getattr(refresh, "last_completed_at", None)
                if isinstance(last_done, (int, float)) and last_done > 0:
                    local_age = max(0.0, current - float(last_done))
                    snapshot_age = max(snapshot_age, local_age)
                    source_freshness.append("fresh" if local_age <= max_age_s else "stale")
                    source_complete.append(local_age <= max_age_s)
                else:
                    source_freshness.append("unknown")
                    source_complete.append(False)

        # 3. Enrich with managed ACP sessions (keep newest conversation per worktree)
        session_mgr = getattr(app.state, "session_manager", None)
        if session_mgr is not None and hasattr(session_mgr, "list_sessions"):
            for sess in session_mgr.list_sessions():
                target = getattr(sess, "target", None)
                wid = getattr(target, "worktree_id", None) or getattr(sess, "worktree_id", None)
                if not wid:
                    continue
                wid_str = str(wid).strip()
                if not wid_str or wid_str in collisions:
                    continue
                sess_repo = str(
                    getattr(target, "project", None)
                    or getattr(target, "repo", None)
                    or getattr(sess, "project", None)
                    or getattr(sess, "repo", None)
                    or ""
                ).strip()
                sess_machine = str(
                    getattr(target, "host", None)
                    or getattr(target, "machine", None)
                    or getattr(sess, "target_host", None)
                    or getattr(sess, "machine", None)
                    or ""
                ).strip()
                sess_spoke = str(
                    getattr(target, "spoke_id", None) or getattr(sess, "spoke_id", None) or ""
                ).strip()
                existing = items_by_id.get(wid_str)
                if existing is not None and self._has_owner_conflict(
                    existing,
                    repo=sess_repo,
                    machine=sess_machine,
                    spoke_id=sess_spoke,
                ):
                    collisions.append(wid_str)
                    continue
                item = self._ensure_item(items_by_id, wid_str, machine=sess_machine)
                if sess_repo and not item.repo:
                    item.repo = sess_repo
                if sess_spoke and not item.spoke_id:
                    item.spoke_id = sess_spoke
                st = getattr(sess, "status", None)
                st_str = str(getattr(st, "value", st) or "").lower()
                if st_str in ("running", "starting"):
                    item.state = "running"
                elif st_str == "idle" and item.state != "running":
                    item.state = "idle"
                ev_log = getattr(sess, "event_log", None)
                if not isinstance(ev_log, EventLog):
                    get_log = getattr(session_mgr, "get_event_log", None)
                    if callable(get_log):
                        ev_log = get_log(getattr(sess, "session_id", ""))
                if isinstance(ev_log, EventLog):
                    u, a, age = extract_turn_excerpts_from_log(ev_log, now=current)
                    self._apply_newer_excerpts(item, u, a, age)

        # Select one authoritative live registration per worktree by (registered_at, updated_at)
        # while verifying qualified owner identity (repo/project, machine, spoke_id).
        live_store = getattr(app.state, "live_event_store", None)
        db = getattr(app.state, "db", None)
        if db is not None and hasattr(db, "list_fresh_live_sessions"):
            try:
                live_rows = db.list_fresh_live_sessions(now=current)
            except Exception:
                live_rows = []
            live_by_wt: dict[str, list[tuple[tuple[float, float], Any, str, str, str]]] = {}
            for row in live_rows:
                wid = (
                    row.get("worktree_id")
                    if isinstance(row, dict)
                    else getattr(row, "worktree_id", None)
                )
                if not wid:
                    continue
                wid_str = str(wid).strip()
                if not wid_str:
                    continue
                reg_raw = (
                    row.get("registered_at")
                    if isinstance(row, dict)
                    else getattr(row, "registered_at", 0.0)
                )
                upd_raw = (
                    row.get("updated_at")
                    if isinstance(row, dict)
                    else getattr(row, "updated_at", 0.0)
                )
                order_key = (
                    float(reg_raw) if isinstance(reg_raw, (int, float)) else 0.0,
                    float(upd_raw) if isinstance(upd_raw, (int, float)) else 0.0,
                )
                row_repo = str(
                    (
                        (row.get("repo") or row.get("project"))
                        if isinstance(row, dict)
                        else (getattr(row, "repo", None) or getattr(row, "project", None))
                    )
                    or ""
                ).strip()
                row_machine = str(
                    (
                        row.get("machine")
                        if isinstance(row, dict)
                        else getattr(row, "machine", None)
                    )
                    or ""
                ).strip()
                row_spoke = str(
                    (
                        row.get("spoke_id")
                        if isinstance(row, dict)
                        else getattr(row, "spoke_id", None)
                    )
                    or ""
                ).strip()
                live_by_wt.setdefault(wid_str, []).append(
                    (order_key, row, row_repo, row_machine, row_spoke)
                )

            for wid_str, group_rows in live_by_wt.items():
                if wid_str in collisions:
                    continue
                existing = items_by_id.get(wid_str)
                seen_repo = existing.repo if existing is not None else ""
                seen_machine = existing.machine if existing is not None else ""
                seen_spoke = existing.spoke_id if existing is not None else ""
                conflict = False
                best_key: tuple[float, float] | None = None
                best_row: Any = None
                best_owner: tuple[str, str, str] = ("", "", "")
                for order_key, row, r_repo, r_machine, r_spoke in group_rows:
                    if (
                        (seen_repo and r_repo and seen_repo != r_repo)
                        or (seen_machine and r_machine and seen_machine != r_machine)
                        or (seen_spoke and r_spoke and seen_spoke != r_spoke)
                    ):
                        conflict = True
                        break
                    if r_repo and not seen_repo:
                        seen_repo = r_repo
                    if r_machine and not seen_machine:
                        seen_machine = r_machine
                    if r_spoke and not seen_spoke:
                        seen_spoke = r_spoke
                    if best_key is None or order_key > best_key:
                        best_key = order_key
                        best_row = row
                        best_owner = (r_repo, r_machine, r_spoke)
                if conflict or best_row is None:
                    if conflict:
                        collisions.append(wid_str)
                    continue
                live_sid = (
                    best_row.get("session_id")
                    if isinstance(best_row, dict)
                    else getattr(best_row, "session_id", None)
                )
                item = self._ensure_item(items_by_id, wid_str, machine=best_owner[1])
                if best_owner[0] and not item.repo:
                    item.repo = best_owner[0]
                if best_owner[2] and not item.spoke_id:
                    item.spoke_id = best_owner[2]
                turn_state = (
                    best_row.get("turn_state")
                    if isinstance(best_row, dict)
                    else getattr(best_row, "turn_state", None)
                )
                item.state = "running" if turn_state == "running" else "live"
                if live_store is not None and live_sid and hasattr(live_store, "get"):
                    ev_log = live_store.get(str(live_sid))
                    if isinstance(ev_log, EventLog):
                        u, a, age = extract_turn_excerpts_from_log(ev_log, now=current)
                        self._apply_newer_excerpts(item, u, a, age)

        # Fail closed on cross-project / cross-machine / cross-spoke worktree ID collisions.
        if collisions:
            source_complete.append(False)
            source_freshness.append("stale")

        # Fail closed when no inventory source exists or any source is incomplete/stale.
        fresh_rank = {"unavailable": 3, "unknown": 2, "stale": 1, "fresh": 0}
        if not source_freshness:
            inventory_freshness = "unavailable"
            inventory_complete = False
        else:
            inventory_freshness = max(
                source_freshness,
                key=lambda f: fresh_rank.get(f, 2),
            )
            inventory_complete = all(source_complete)

        # 4. Apply external programmatic enrichments (effort intents, worktree notes)
        for wid, item in items_by_id.items():
            if item.effort and item.effort in enrichment.effort_intents:
                item.effort_intent = enrichment.effort_intents[item.effort]
            note = enrichment.worktree_notes.get(wid) or enrichment.worktree_notes.get(
                item.short_id
            )
            if note:
                item.extra_note = note

        # Deterministic ordering: running/live first, then most recent turn, then id
        def _sort_key(it: WorktreeSnapshotItem) -> tuple[int, float, str]:
            state_rank = 0 if it.state == "running" else (1 if it.state == "live" else 2)
            age_rank = it.last_turn_age_s if it.last_turn_age_s is not None else 1e12
            return (state_rank, age_rank, it.worktree_id)

        ordered = sorted(items_by_id.values(), key=_sort_key)
        return FleetSnapshot(
            snapshot_at=current,
            snapshot_age_s=snapshot_age,
            source=source,
            inventory_freshness=inventory_freshness,
            inventory_complete=inventory_complete,
            spoke_health=spoke_health,
            active_holds=enrichment.active_holds,
            domain_glossary=enrichment.domain_glossary,
            agents=ordered,
        )

    @staticmethod
    def _apply_newer_excerpts(
        item: WorktreeSnapshotItem,
        user_text: str,
        assistant_text: str,
        age_s: float | None,
    ) -> None:
        """Update item excerpts only when the candidate log is newer than existing state."""
        if not user_text and not assistant_text and age_s is None:
            return
        if item.last_turn_age_s is not None and age_s is not None and age_s > item.last_turn_age_s:
            return
        if (
            item.last_turn_age_s is not None
            and age_s is None
            and (item.last_user_prompt or item.last_assistant_message)
        ):
            return
        if user_text:
            item.last_user_prompt = user_text
        if assistant_text:
            item.last_assistant_message = assistant_text
        if age_s is not None:
            item.last_turn_age_s = age_s

    def _ensure_item(
        self,
        items: dict[str, WorktreeSnapshotItem],
        worktree_id: str,
        *,
        machine: str = "",
    ) -> WorktreeSnapshotItem:
        existing = items.get(worktree_id)
        if existing is not None:
            if machine and not existing.machine:
                existing.machine = machine
            return existing
        short_id = worktree_id.rsplit("-", 1)[-1]
        item = WorktreeSnapshotItem(worktree_id=worktree_id, short_id=short_id, machine=machine)
        items[worktree_id] = item
        return item

    @staticmethod
    def _has_owner_conflict(
        existing: WorktreeSnapshotItem,
        *,
        repo: str = "",
        machine: str = "",
        spoke_id: str = "",
    ) -> bool:
        repo_conflict = bool(existing.repo and repo and existing.repo != repo)
        spoke_conflict = bool(existing.spoke_id and spoke_id and existing.spoke_id != spoke_id)
        machine_conflict = bool(existing.machine and machine and existing.machine != machine)
        return repo_conflict or spoke_conflict or machine_conflict

    def _merge_worktree_dict(
        self,
        items: dict[str, WorktreeSnapshotItem],
        raw: dict[str, Any],
        *,
        default_repo: str = "",
        collisions: list[str] | None = None,
    ) -> None:
        wid = str(raw.get("id") or raw.get("worktree_id") or "").strip()
        if not wid:
            return
        incoming_repo = str(raw.get("repo") or raw.get("project") or default_repo or "").strip()
        incoming_spoke = str(raw.get("spoke_id") or "").strip()
        incoming_machine = str(raw.get("machine") or "").strip()
        existing = items.get(wid)
        if existing is not None and self._has_owner_conflict(
            existing,
            repo=incoming_repo,
            machine=incoming_machine,
            spoke_id=incoming_spoke,
        ):
            if collisions is not None:
                collisions.append(wid)
            return
        item = self._ensure_item(items, wid, machine=incoming_machine)
        if incoming_repo:
            item.repo = incoming_repo
        if incoming_spoke:
            item.spoke_id = incoming_spoke
        item.title = str(raw.get("title") or item.title)
        item.summary = str(raw.get("summary") or item.summary)
        item.recent_activity = str(raw.get("activity") or item.recent_activity)
        effort = raw.get("active_effort")
        if isinstance(effort, dict):
            item.effort = str(effort.get("slug") or effort.get("path") or item.effort)
        elif isinstance(effort, str) and effort.strip():
            item.effort = effort.strip()
        if raw.get("status"):
            raw_status = str(raw["status"]).lower()
            if raw_status in ("running", "live", "idle", "active", "finalized"):
                item.state = raw_status
        prs = raw.get("open_prs")
        if isinstance(prs, list):
            item.open_prs = [str(p) for p in prs if p]
        elif raw.get("pr_number"):
            item.open_prs = [f"#{raw['pr_number']}"]
