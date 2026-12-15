"""Execution-space locality helpers for guarded placement admission."""

from __future__ import annotations

import socket
from collections.abc import Mapping
from typing import Any


def local_machine_key(
    resolver: Any = None, *, fallback_machine: str | None = None,
) -> str:
    """Selected logical execution-space key, with explicit legacy hostname fallback."""
    selected = getattr(getattr(resolver, "_local_machine", None), "key", None)
    if isinstance(selected, str) and selected.strip():
        return selected.strip().casefold()
    if isinstance(fallback_machine, str) and fallback_machine.strip():
        return fallback_machine.strip().casefold()
    return socket.gethostname().split(".", 1)[0].casefold()


def _local_machine_aliases(local_machine: str | None) -> frozenset[str]:
    """Accepted machine names for this execution space: logical key + legacy hostname."""
    keys: set[str] = set()
    if isinstance(local_machine, str) and local_machine.strip():
        clean = local_machine.strip().casefold()
        keys.add(clean)
        keys.add(clean.split(".", 1)[0])
    host = socket.gethostname().strip()
    if host:
        keys.add(host.casefold())
        keys.add(host.split(".", 1)[0].casefold())
    return frozenset(keys)


def _resolver_foreign_machines(
    resolver: Any, local_machine: str | None,
) -> frozenset[str]:
    """Return registered execution-space keys in ``resolver.machines`` other than ``local_machine``."""
    machines = getattr(resolver, "machines", None)
    if not isinstance(machines, Mapping):
        return frozenset()
    local_clean = (
        local_machine.strip().casefold()
        if isinstance(local_machine, str) and local_machine.strip()
        else None
    )
    return frozenset(
        k.strip().casefold()
        for k in machines
        if isinstance(k, str) and k.strip() and k.strip().casefold() != local_clean
    )


def sync_resolver_locality(db: Any, resolver: Any) -> str:
    """Propagate local and registered foreign execution-space keys onto ``db``."""
    local_key = getattr(getattr(resolver, "_local_machine", None), "key", None)
    if isinstance(local_key, str) and local_key.strip():
        db._local_machine = local_key.strip().casefold()
    local_host = local_machine_key(
        resolver, fallback_machine=getattr(db, "_local_machine", None),
    )
    foreign = _resolver_foreign_machines(resolver, local_host)
    if foreign or isinstance(getattr(resolver, "machines", None), Mapping):
        db._foreign_machine_keys = foreign
    return local_host


def _manager_local_machine(mgr: Any) -> str:
    resolver = getattr(mgr, "_resolver", None)
    db = getattr(mgr, "db", None) or getattr(mgr, "_db", None)
    db_machine = getattr(db, "_local_machine", None)
    return local_machine_key(resolver, fallback_machine=db_machine)


def _manager_foreign_machines(mgr: Any) -> frozenset[str]:
    resolver = getattr(mgr, "_resolver", None)
    db = getattr(mgr, "db", None) or getattr(mgr, "_db", None)
    local_host = _manager_local_machine(mgr)
    from_resolver = _resolver_foreign_machines(resolver, local_host)
    if from_resolver:
        return from_resolver
    raw: object = getattr(db, "_foreign_machine_keys", None)
    if isinstance(raw, (frozenset, set, list, tuple)):
        return frozenset(k for k in raw if isinstance(k, str))
    return frozenset()


def is_local_machine_name(
    machine: str | None,
    local_machine: str | None,
    *,
    foreign_machines: frozenset[str] | set[str] | tuple[str, ...] | None = None,
) -> bool:
    """Return True when ``machine`` matches this local execution space or legacy hostname.

    Registered execution-space keys resolve strictly before legacy hostname
    fallback so an explicitly foreign key (e.g. ``workstation`` when this bridge
    is ``workstation-wsl``) never becomes local merely because OS hostname matches.
    """
    if not isinstance(machine, str) or not machine.strip():
        return True
    cand = machine.strip().casefold()
    short = cand.split(".", 1)[0]
    local_clean = (
        local_machine.strip().casefold()
        if isinstance(local_machine, str) and local_machine.strip()
        else None
    )
    if local_clean and cand == local_clean:
        return True
    foreign = frozenset(
        k.strip().casefold()
        for k in (foreign_machines or ())
        if isinstance(k, str) and k.strip()
    )
    if cand in foreign or short in foreign:
        return False
    if local_clean and local_clean.endswith("-wsl") and cand == local_clean[:-4]:
        return False
    aliases = _local_machine_aliases(local_machine) - foreign
    return cand in aliases or short in aliases


def _is_local_live_row(
    row: Mapping[str, Any],
    local_machine: str | None,
    *,
    foreign_machines: frozenset[str] | set[str] | tuple[str, ...] | None = None,
) -> bool:
    """Return True only when a ``live_sessions`` row belongs to this local execution space."""
    if row.get("venue"):
        return False
    return is_local_machine_name(
        row.get("machine"), local_machine, foreign_machines=foreign_machines,
    )


def _is_local_agent_config(resolver: Any, cfg: Any) -> bool:
    """Return True iff ``cfg`` represents a local target (not command or remote SSH)."""
    explicit_type = getattr(cfg, "type", None)
    if explicit_type is not None and explicit_type != "local":
        return False
    if getattr(cfg, "spawn_command", None):
        return False
    host = getattr(cfg, "host", None)
    if host:
        is_loopback = getattr(resolver, "_is_local_loopback_agent", None)
        if callable(is_loopback):
            try:
                return bool(is_loopback(cfg))
            except Exception:
                return False
        return False
    return True


def is_explicitly_foreign_machine(
    machine: str | None,
    local_machine: str | None,
    *,
    foreign_machines: frozenset[str] | set[str] | tuple[str, ...] | None = None,
) -> bool:
    """Return True if ``machine`` names a registered foreign execution space."""
    if not isinstance(machine, str) or not machine.strip():
        return False
    cand = machine.strip().casefold()
    short = cand.split(".", 1)[0]
    local_clean = (
        local_machine.strip().casefold()
        if isinstance(local_machine, str) and local_machine.strip()
        else None
    )
    if local_clean and cand == local_clean:
        return False
    foreign = frozenset(
        k.strip().casefold()
        for k in (foreign_machines or ())
        if isinstance(k, str) and k.strip()
    )
    if cand in foreign or short in foreign:
        return True
    return bool(local_clean and local_clean.endswith("-wsl") and cand == local_clean[:-4])


async def preflight_anchor_target_before_resolve(
    req: Any, agent_name: str, resolver: Any,
) -> None:
    """Reject nonlocal anchor break-glass targets before provider readiness or activation."""
    if not getattr(req, "anchor_direct", False) and getattr(req, "anchor_break_glass", None) is None:
        return
    from .agent_registry import _split_repo_venue
    from .placement_admission import PlacementAdmissionError
    from .remote_acp_config import is_remote_address

    def _refuse() -> PlacementAdmissionError:
        return PlacementAdmissionError(
            "anchor_eligibility_refused",
            "Anchor break-glass is only supported for local repository targets",
        )

    if is_remote_address(agent_name):
        raise _refuse()
    parse_ns = getattr(resolver, "_parse_namespaced_agent", None)
    ns = parse_ns(agent_name) if callable(parse_ns) else None
    if ns is not None:
        prefix, _ = ns
        if prefix != "admin":
            raise _refuse()
        return
    agents = getattr(resolver, "agents", None)
    canon_fn = getattr(resolver, "canonical_agent_name", None)
    static_name = canon_fn(agent_name) if callable(canon_fn) else None
    if static_name is None and isinstance(agents, Mapping) and agent_name in agents:
        static_name = agent_name
    if static_name and isinstance(agents, Mapping) and static_name in agents:
        cfg = agents[static_name]
        if not _is_local_agent_config(resolver, cfg) or getattr(cfg, "codespace", None):
            raise _refuse()
        return
    repo, _venue = _split_repo_venue(agent_name)
    if repo is not None:
        raise _refuse()
    gather = getattr(resolver, "_gather_bare_candidates", None)
    if callable(gather):
        candidates = await gather(agent_name)
        if candidates:
            # Bare candidates come from non-local namespace providers (codespace, container, etc.).
            if all(not str(qualified).startswith("admin:") for qualified, _, _ in candidates):
                raise _refuse()


def find_stale_cli_worktree_candidates(
    db: Any,
    *,
    worktree_id: str | None,
    target_keys: frozenset[str],
    exclude: set[str],
    local_host: str,
    foreign_hosts: frozenset[str],
    live_overrides: Mapping[str, str],
    now: float | None = None,
) -> dict[str, set[str]]:
    """Collect non-fresh or purged local CLI rows whose Worktrees head may still block creation."""
    import time

    from .db_core import LIVE_SESSION_STALE_SECONDS, live_session_is_fresh
    from .placement_admission import lexical_path_key, norm_path

    ts = time.time() if now is None else float(now)
    stale_by_wt: dict[str, set[str]] = {}
    fresh_live_ids: set[str] = set()
    if worktree_id:
        for row in db.execute_read(
            "SELECT session_id, status, updated_at, pid, machine, venue FROM live_sessions "
            "WHERE worktree_id = ? AND status != 'taken-over'",
            (worktree_id,),
        ):
            r_dict = dict(row)
            if (
                row["session_id"] not in exclude
                and _is_local_live_row(r_dict, local_host, foreign_machines=foreign_hosts)
            ):
                if live_session_is_fresh(r_dict, ts, LIVE_SESSION_STALE_SECONDS):
                    fresh_live_ids.add(row["session_id"])
                else:
                    stale_by_wt.setdefault(worktree_id, set()).add(row["session_id"])
        try:
            durable_wt_rows = db.execute_read(
                "SELECT session_id, machine, venue FROM cli_placement_assignments "
                "WHERE worktree_id = ?",
                (worktree_id,),
            )
        except Exception:
            durable_wt_rows = []
        for row in durable_wt_rows:
            sid = row["session_id"]
            if (
                sid
                and sid not in exclude
                and sid not in fresh_live_ids
                and _is_local_live_row(dict(row), local_host, foreign_machines=foreign_hosts)
            ):
                stale_by_wt.setdefault(worktree_id, set()).add(sid)
    if target_keys:
        for row in db.execute_read(
            "SELECT session_id, worktree_id, cwd, canonical_cwd, status, updated_at, pid, machine, venue "
            "FROM live_sessions WHERE worktree_id IS NOT NULL AND status != 'taken-over'",
        ):
            r_wt = row["worktree_id"]
            r_dict = dict(row)
            if (
                not r_wt
                or row["session_id"] in exclude
                or not _is_local_live_row(r_dict, local_host, foreign_machines=foreign_hosts)
            ):
                continue
            if live_session_is_fresh(r_dict, ts, LIVE_SESSION_STALE_SECONDS):
                fresh_live_ids.add(row["session_id"])
                continue
            r_dirs = {
                d for d in (
                    lexical_path_key(row["cwd"]),
                    lexical_path_key(row["canonical_cwd"]),
                    lexical_path_key(live_overrides.get(row["session_id"])),
                ) if d is not None
            }
            if r_dirs & target_keys:
                stale_by_wt.setdefault(r_wt, set()).add(row["session_id"])
        try:
            durable_dir_rows = db.execute_read(
                "SELECT session_id, worktree_id, cwd, canonical_cwd, machine, venue "
                "FROM cli_placement_assignments WHERE worktree_id IS NOT NULL",
            )
        except Exception:
            durable_dir_rows = []
        for row in durable_dir_rows:
            r_wt = row["worktree_id"]
            sid = row["session_id"]
            if (
                not r_wt
                or not sid
                or sid in exclude
                or sid in fresh_live_ids
                or not _is_local_live_row(dict(row), local_host, foreign_machines=foreign_hosts)
            ):
                continue
            r_dirs = {
                d for d in (
                    lexical_path_key(row["cwd"]),
                    lexical_path_key(row["canonical_cwd"]),
                    lexical_path_key(live_overrides.get(sid)),
                ) if d is not None
            }
            if not (r_dirs & target_keys) and row["cwd"] and not row["canonical_cwd"]:
                resolved_cwd = norm_path(row["cwd"])
                if resolved_cwd:
                    r_dirs.add(resolved_cwd)
            if r_dirs & target_keys:
                stale_by_wt.setdefault(r_wt, set()).add(sid)
    return stale_by_wt


def _prune_concluded_cli_assignments(db: Any, worktree_id: str, session_ids: list[str]) -> None:
    """Drop concluded durable CLI assignment rows once Worktrees confirms they are no longer head."""
    import contextlib

    if not session_ids or db is None or getattr(db, "_read_only", False):
        return
    placeholders = ",".join("?" * len(session_ids))
    with contextlib.suppress(Exception):
        conn = db._get_conn()
        with db._write_lock:
            conn.execute(
                "DELETE FROM cli_placement_assignments "
                f"WHERE worktree_id=? AND session_id IN ({placeholders}) "
                "AND session_id NOT IN (SELECT session_id FROM live_sessions)",
                (worktree_id, *session_ids),
            )
            conn.commit()


def verify_stale_cli_heads(
    stale_by_wt: Mapping[str, set[str]],
    *,
    head_cache: dict[str, Any] | None = None,
    db: Any = None,
) -> None:
    """Resolve Worktrees heads (reusing ``head_cache``) and refuse pending handoffs or active heads."""
    if not stale_by_wt:
        return
    from .placement_admission import PlacementAdmissionError
    from .worktree_head import resolve_head

    cache = head_cache if head_cache is not None else {}
    for check_wt, candidates in stale_by_wt.items():
        head = cache.get(check_wt)
        if head is None:
            head = resolve_head(check_wt)
            cache[check_wt] = head
        if getattr(head, "pending_handoff", False):
            raise PlacementAdmissionError(
                "placement_assigned",
                f"Workspace {check_wt} has a pending handoff; wait for handoff completion before creating another",
                worktree_id=check_wt,
                existing_session_id=getattr(head, "head_session", None),
            )
        active_head = getattr(head, "head_session", None) if getattr(head, "active", False) else None
        if active_head is not None and active_head in candidates:
            raise PlacementAdmissionError(
                "placement_assigned",
                f"Workspace {check_wt} has an unconcluded CLI session ({active_head}); "
                "attach/resume or explicitly end it before creating another",
                worktree_id=check_wt,
                existing_session_id=active_head,
            )
        if getattr(head, "tracked", False):
            concluded = [cid for cid in candidates if cid != active_head]
            if concluded:
                _prune_concluded_cli_assignments(db, check_wt, concluded)


async def verify_stale_cli_heads_async(
    stale_by_wt: Mapping[str, set[str]],
    *,
    head_cache: dict[str, Any] | None = None,
    db: Any = None,
) -> None:
    """Run Worktrees head checks off the async event loop when uncached subprocess calls are needed."""
    import asyncio

    if not stale_by_wt:
        return
    if head_cache is not None and all(wt in head_cache for wt in stale_by_wt):
        verify_stale_cli_heads(stale_by_wt, head_cache=head_cache, db=db)
        return
    await asyncio.to_thread(verify_stale_cli_heads, stale_by_wt, head_cache=head_cache, db=db)


def collect_durable_cli_assignments_in_tx(
    conn: Any,
    *,
    worktree_id: str | None,
    target_keys: frozenset[str],
    exclude: set[str],
    local_machine: str,
    foreign_machines: frozenset[str],
    live_canonical_overrides: Mapping[str, str],
) -> dict[str, set[str]]:
    """Collect matching local ``cli_placement_assignments`` inside an open SQLite transaction (no I/O)."""
    from .placement_admission import lexical_path_key

    out: dict[str, set[str]] = {}
    if worktree_id:
        try:
            wt_rows = conn.execute(
                "SELECT session_id, machine, venue FROM cli_placement_assignments WHERE worktree_id = ?",
                (worktree_id,),
            ).fetchall()
        except Exception:
            wt_rows = []
        for row in wt_rows:
            sid = row["session_id"]
            if (
                sid
                and sid not in exclude
                and _is_local_live_row(dict(row), local_machine, foreign_machines=foreign_machines)
            ):
                out.setdefault(worktree_id, set()).add(sid)
    if target_keys:
        try:
            dir_rows = conn.execute(
                "SELECT session_id, worktree_id, cwd, canonical_cwd, machine, venue "
                "FROM cli_placement_assignments WHERE worktree_id IS NOT NULL",
            ).fetchall()
        except Exception:
            dir_rows = []
        for row in dir_rows:
            r_wt = row["worktree_id"]
            sid = row["session_id"]
            if (
                not r_wt
                or not sid
                or sid in exclude
                or not _is_local_live_row(dict(row), local_machine, foreign_machines=foreign_machines)
            ):
                continue
            r_dirs = {
                d
                for d in (
                    lexical_path_key(row["cwd"]),
                    lexical_path_key(row["canonical_cwd"]),
                    lexical_path_key(live_canonical_overrides.get(sid)),
                )
                if d is not None
            }
            if r_dirs & target_keys:
                out.setdefault(r_wt, set()).add(sid)
    return out


class DurableCliVerificationRequired(Exception):
    """Internal signal that durable CLI assignments require off-loop head verification."""

    def __init__(self, pending: dict[str, set[str]]) -> None:
        super().__init__("durable CLI head verification required")
        self.pending = pending


async def create_session_async(db: Any, *args: Any, **kwargs: Any) -> Any:
    """Invoke ``db.create_session`` while offloading durable CLI head revalidation off the event loop."""
    import asyncio
    import inspect

    try:
        sig = inspect.signature(db.create_session)
        supports_defer = (
            "_defer_durable_cli_check" in sig.parameters
            or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        )
    except (TypeError, ValueError):
        supports_defer = False
    if not supports_defer:
        return db.create_session(*args, **kwargs)
    verified_durable: set[tuple[str, str]] = set()
    for _attempt in range(5):
        try:
            return db.create_session(
                *args,
                _defer_durable_cli_check=True,
                _verified_durable=verified_durable,
                **kwargs,
            )
        except DurableCliVerificationRequired as exc:
            pending = exc.pending
            await asyncio.to_thread(verify_stale_cli_heads, pending, head_cache={}, db=db)
            for wt_k, sids in pending.items():
                for s_id in sids:
                    verified_durable.add((wt_k, s_id))
    from .placement_admission import PlacementAdmissionError

    raise PlacementAdmissionError(
        "placement_assigned",
        "Durable CLI placement assignments changed concurrently during admission",
        worktree_id=kwargs.get("placement_worktree_id"),
    )


async def check_placement_before_start_async(
    manager: Any,
    target: Any,
    *,
    exclude_session_ids: tuple[str, ...] = (),
    placement_anchor_dir: str | None = None,
    allow_additional_anchor: bool = False,
    agent_name: str | None = None,
    resolved_dir: str | None = None,
    head_cache: dict[str, Any] | None = None,
) -> None:
    """Run cheap SQLite placement check, then offload any stale-CLI head queries off the event loop."""
    from .placement_admission import check_placement_before_start

    stale = check_placement_before_start(
        manager,
        target,
        exclude_session_ids=exclude_session_ids,
        placement_anchor_dir=placement_anchor_dir,
        allow_additional_anchor=allow_additional_anchor,
        agent_name=agent_name,
        resolved_dir=resolved_dir,
        head_cache=head_cache,
        defer_head_check=True,
    )
    if stale:
        await verify_stale_cli_heads_async(stale, head_cache=head_cache, db=getattr(manager, "db", None))


def v2_record_is_superseded_inactive(rec: Any, db: Any) -> bool:
    """Return True when a stopped V2 record was superseded by a handoff and not explicitly reactivated."""
    from .placement_admission import _is_reactivated_row

    state_val = getattr(getattr(rec, "state", None), "value", None)
    if state_val != "stopped":
        return False
    meta = getattr(rec, "metadata", None) or {}
    db_row = db.get_session(rec.session_id) if db is not None else None
    has_successor = bool(
        meta.get("successor_session_id")
        or meta.get("successor_id")
        or (db_row is not None and db_row.get("successor_id"))
    )
    if not has_successor:
        return False
    if db_row is not None and (
        db_row.get("status") in {"created", "starting", "running", "idle"}
        or _is_reactivated_row(db_row)
    ):
        return False
    return True


def v2_record_dir_keys(
    facade: Any,
    rec: Any,
    db: Any,
    target_keys: frozenset[str],
) -> frozenset[str]:
    """Return placement directory keys for a V2 record without repeating synchronous FS walks."""
    import json

    from .placement_admission import _dir_keys, lexical_path_key
    from .placement_resume import _is_descendant_of_any

    raw_cwd = getattr(rec, "cwd", None)
    lex_cwd = lexical_path_key(raw_cwd)
    # Reuse persisted placement_dir from SQLite when available (zero realpath/.git probes),
    # re-probing only if the record lies strictly beneath target_keys (post-create Git init).
    db_row = db.get_session(rec.session_id) if db is not None else None
    persisted: str | None = None
    if db_row is not None:
        raw_cfg = db_row.get("config_json")
        if isinstance(raw_cfg, str) and "placement_dir" in raw_cfg:
            try:
                cfg_obj = json.loads(raw_cfg)
                if isinstance(cfg_obj, dict) and isinstance(cfg_obj.get("placement_dir"), str):
                    persisted = lexical_path_key(cfg_obj["placement_dir"])
            except Exception:
                persisted = None
    needs_descendant_probe = bool(
        target_keys
        and (
            _is_descendant_of_any(lex_cwd, target_keys)
            or _is_descendant_of_any(persisted, target_keys)
        )
    )
    if persisted and not needs_descendant_probe:
        return frozenset(k for k in (persisted, lex_cwd) if k)

    cache: dict[tuple[str, str], frozenset[str]] = facade.__dict__.setdefault(
        "_v2_record_dir_keys_cache", {}
    )
    cache_key = (str(rec.session_id), str(raw_cwd or ""))
    if not needs_descendant_probe and cache_key in cache:
        return cache[cache_key]
    keys = _dir_keys(raw_cwd)
    if persisted:
        keys = keys | frozenset({persisted})
    if len(cache) >= 256:
        cache.clear()
    cache[cache_key] = keys
    return keys


def reconcile_interrupted_v2_reservations(facade: Any) -> int:
    """Release interrupted pre-registration ``_core_v2_owned`` STARTING rows missing from V2 registry."""
    import contextlib
    import json

    db = facade._legacy_db() if hasattr(facade, "_legacy_db") else None
    if db is None:
        return 0
    released = 0
    try:
        rows = db.execute_read(
            "SELECT id, target_json FROM sessions WHERE status = 'starting' AND target_type = 'local'"
        )
    except Exception:
        return 0
    for row in rows:
        sid = row["id"]
        raw_target = row["target_json"]
        if not sid or not isinstance(raw_target, str) or "_core_v2_owned" not in raw_target:
            continue
        try:
            target_obj = json.loads(raw_target)
            venue = target_obj.get("venue") if isinstance(target_obj, dict) else None
        except Exception:
            continue
        if not (isinstance(venue, dict) and venue.get("_core_v2_owned") is True):
            continue
        inflight = getattr(facade, "__dict__", {}).get("_v2_guarded_start_inflight") or {}
        if inflight.get(sid, 0) > 0:
            continue
        if facade._registry.get(sid) is not None:
            continue
        with contextlib.suppress(Exception):
            db.delete_session(sid, release_ownership=True)
            released += 1
    return released


async def start_v2_handoff_successor_guarded(
    facade: Any,
    target: Any,
    *,
    predecessor_id: str,
    agent_name: str | None,
    caller_id: str | None,
    caller_session_id: str | None,
    permission_callback: Any | None,
    mcp_servers: Any | None,
    copilot_args: Any | None,
    env_overrides: Any | None,
    caller_owner_ref: str | None,
    model: str | None,
    effort: str | None,
    cwd: str | None,
    metadata: dict[str, Any],
) -> Any:
    """Reserve successor placement with ``placement_replaces`` before awaiting V2 handoff startup."""
    import contextlib
    import json
    import time
    import uuid
    from dataclasses import replace as _replace

    from .placement_admission import start_placement_kwargs

    inflight: dict[str, int] = facade.__dict__.setdefault("_v2_guarded_start_inflight", {})
    reserved_sid: str | None = None
    legacy = getattr(facade, "_legacy", None)
    db = facade._legacy_db() if hasattr(facade, "_legacy_db") else None
    if getattr(target, "type", None) == "local" and legacy is not None and db is not None:
        pred_row = db.get_session(predecessor_id)
        allow_additional_anchor = False
        placement_anchor_dir: str | None = None
        if pred_row is not None and isinstance(pred_row.get("config_json"), str):
            with contextlib.suppress(Exception):
                pred_cfg = json.loads(pred_row["config_json"])
                if isinstance(pred_cfg, dict):
                    allow_additional_anchor = bool(pred_cfg.get("allow_additional_anchor"))
                    if pred_cfg.get("anchor_direct") and isinstance(pred_cfg.get("placement_dir"), str):
                        placement_anchor_dir = pred_cfg["placement_dir"]
        head_cache: dict[str, Any] = {}
        await check_placement_before_start_async(
            legacy,
            target,
            exclude_session_ids=(predecessor_id,),
            placement_anchor_dir=placement_anchor_dir,
            allow_additional_anchor=allow_additional_anchor,
            agent_name=agent_name,
            head_cache=head_cache,
        )
        reserved_sid = f"v2-{uuid.uuid4().hex[:12]}"
        venue = dict(target.venue) if isinstance(target.venue, dict) else {}
        venue["_core_v2_owned"] = True
        shadow = _replace(target, venue=venue)
        p_kwargs = start_placement_kwargs(
            legacy,
            target,
            prepared_local_cwd=cwd or target.cwd,
            placement_anchor_dir=placement_anchor_dir,
            allow_additional_anchor=allow_additional_anchor,
            replace_session_id=predecessor_id,
        )
        await create_session_async(
            db,
            reserved_sid,
            reserved_sid,
            agent_name,
            cwd or target.cwd or ".",
            "local",
            "starting",
            time.time(),
            target_json=shadow.to_json(),
            caller_id=caller_id,
            caller_session_id=caller_session_id,
            background_recovery_enabled=True,
            **p_kwargs,
        )
        inflight[reserved_sid] = inflight.get(reserved_sid, 0) + 1

    succeeded = False
    resolved_sid: str | None = None
    try:
        successor = await facade.start_session(
            target=target,
            agent_name=agent_name,
            caller_id=caller_id,
            caller_session_id=caller_session_id,
            permission_callback=permission_callback,
            mcp_servers=mcp_servers,
            copilot_args=copilot_args,
            env_overrides=env_overrides,
            caller_owner_ref=caller_owner_ref,
            model=model,
            effort=effort,
            cwd=cwd,
            session_id=reserved_sid,
            use_core_v2=True,
            metadata=metadata,
        )
        succeeded = True
        resolved_sid = str(successor.session_id)
    finally:
        if reserved_sid is not None:
            remaining = inflight.get(reserved_sid, 1) - 1
            if remaining <= 0:
                inflight.pop(reserved_sid, None)
            else:
                inflight[reserved_sid] = remaining
            unused = (not succeeded) or (resolved_sid != reserved_sid)
            actors = getattr(facade, "_actors", None)
            has_actor = isinstance(actors, Mapping) and reserved_sid in actors
            is_starting_fn = getattr(facade, "_is_starting", None)
            starting = bool(callable(is_starting_fn) and is_starting_fn(reserved_sid))
            if (
                unused
                and remaining <= 0
                and facade._registry.get(reserved_sid) is None
                and not has_actor
                and not starting
                and db is not None
            ):
                with contextlib.suppress(Exception):
                    db.delete_session(reserved_sid, release_ownership=True)
    if resolved_sid is not None and resolved_sid == reserved_sid and db is not None:
        with contextlib.suppress(Exception):
            db.update_session_status(resolved_sid, "idle", time.time())
    return successor


async def ensure_v2_local_placement_admitted(
    facade: Any,
    target: Any,
    *,
    sid: str,
    agent_name: str | None,
    caller_id: str | None,
    caller_session_id: str | None,
    replace_session_id: str | None = None,
) -> str | None:
    """Enforce placement admission and reserve SQLite shadow ownership at the common V2 local boundary."""
    import time
    from dataclasses import replace as _replace

    from .placement_admission import PlacementAdmissionError, _dir_keys, start_placement_kwargs

    if getattr(target, "type", None) != "local":
        return None
    inflight: dict[str, int] = facade.__dict__.setdefault("_v2_guarded_start_inflight", {})
    if inflight.get(sid, 0) > 0:
        inflight[sid] = inflight[sid] + 1
        return sid
    legacy = getattr(facade, "_legacy", None)
    db = facade._legacy_db() if hasattr(facade, "_legacy_db") else None
    exclude = tuple(x for x in (sid, replace_session_id) if x)
    if legacy is not None:
        head_cache: dict[str, Any] = {}
        await check_placement_before_start_async(
            legacy,
            target,
            exclude_session_ids=exclude,
            agent_name=agent_name,
            head_cache=head_cache,
        )
    if inflight.get(sid, 0) > 0:
        inflight[sid] = inflight[sid] + 1
        return sid
    target_keys = _dir_keys(target.cwd)
    for rec in facade._registry.list_all():
        if rec.session_id in exclude or not str(rec.venue_id).startswith("local"):
            continue
        if v2_record_is_superseded_inactive(rec, db):
            continue
        rec_keys = v2_record_dir_keys(facade, rec, db, target_keys)
        if target_keys and bool(rec_keys & target_keys):
            raise PlacementAdmissionError(
                "placement_assigned",
                f"Directory {target.cwd} already has an assigned bridge ({rec.session_id}); "
                "resume it or explicitly end it before creating another",
                worktree_id=target.worktree_id,
                existing_session_id=rec.session_id,
                existing_status=rec.state.value,
            )
    if db is not None and legacy is not None:
        existing_row = db.get_session(sid)
        if existing_row is None:
            venue = dict(target.venue) if isinstance(target.venue, dict) else {}
            venue["_core_v2_owned"] = True
            shadow = _replace(target, venue=venue)
            p_kwargs = start_placement_kwargs(
                legacy,
                target,
                prepared_local_cwd=target.cwd,
                placement_anchor_dir=None,
                allow_additional_anchor=False,
                replace_session_id=replace_session_id,
            )
            await create_session_async(
                db,
                sid,
                sid,
                agent_name,
                target.cwd or ".",
                "local",
                "starting",
                time.time(),
                target_json=shadow.to_json(),
                caller_id=caller_id,
                caller_session_id=caller_session_id,
                background_recovery_enabled=True,
                **p_kwargs,
            )
            inflight[sid] = inflight.get(sid, 0) + 1
            return sid
        prior_status = str(existing_row.get("status") or "")
        if prior_status not in ("created", "starting", "running", "idle"):
            import types

            from .placement_resume import restore_placement_ownership_for_resume

            stub = types.SimpleNamespace(
                session_id=sid,
                target=target,
                status=types.SimpleNamespace(value=prior_status),
                acp_session_id=existing_row.get("acp_session_id"),
            )
            restore_placement_ownership_for_resume(legacy, stub, now=time.time())
            reentry_prior: dict[str, str] = facade.__dict__.setdefault(
                "_v2_direct_reentry_prior_status", {}
            )
            reentry_prior.setdefault(sid, prior_status)
            inflight[sid] = inflight.get(sid, 0) + 1
            return sid
    return None


def finalize_v2_local_placement_reservation(
    facade: Any,
    reserved_sid: str | None,
    *,
    succeeded: bool,
) -> None:
    """Release an unrecorded direct-boundary V2 reservation on failure/cancel, or mark idle on success."""
    import contextlib
    import time

    if reserved_sid is None:
        return
    inflight: dict[str, int] = facade.__dict__.setdefault("_v2_guarded_start_inflight", {})
    reentry_prior: dict[str, str] = facade.__dict__.setdefault(
        "_v2_direct_reentry_prior_status", {}
    )
    remaining = inflight.get(reserved_sid, 1) - 1
    if remaining <= 0:
        inflight.pop(reserved_sid, None)
    else:
        inflight[reserved_sid] = remaining
    db = facade._legacy_db() if hasattr(facade, "_legacy_db") else None
    if db is None:
        if remaining <= 0:
            reentry_prior.pop(reserved_sid, None)
        return
    if succeeded:
        if remaining <= 0:
            reentry_prior.pop(reserved_sid, None)
        with contextlib.suppress(Exception):
            db.update_session_status(reserved_sid, "idle", time.time())
        return
    if remaining > 0:
        return
    prior_status = reentry_prior.pop(reserved_sid, None)
    actors = getattr(facade, "_actors", None)
    actor = actors.get(reserved_sid) if isinstance(actors, Mapping) else None
    has_actor = actor is not None
    is_starting_fn = getattr(facade, "_is_starting", None)
    starting = bool(callable(is_starting_fn) and is_starting_fn(reserved_sid))
    if prior_status is not None:
        actor_state = getattr(getattr(actor.snapshot(), "state", None), "value", None) if actor is not None else None
        actor_active = actor is not None and actor_state != "stopped"
        if not actor_active and not starting:
            with contextlib.suppress(Exception):
                db.update_session_status(reserved_sid, prior_status, time.time())
                db.release_worktree_ownership(session_id=reserved_sid)
        return
    if facade._registry.get(reserved_sid) is None and not has_actor and not starting:
        with contextlib.suppress(Exception):
            db.delete_session(reserved_sid, release_ownership=True)


async def enforce_anchor_policy_async(
    req: Any,
    target: Any,
    resolver: Any,
    mgr: Any,
    *,
    agent_name: str | None = None,
    head_cache: dict[str, Any] | None = None,
) -> tuple[bool, str | None]:
    """Run ``enforce_anchor_policy`` off the event loop when external head queries may run."""
    import asyncio

    from .placement_admission import enforce_anchor_policy

    if getattr(req, "anchor_direct", False):
        raw_sessions = getattr(mgr, "_sessions", None)
        snapshot = tuple(raw_sessions.values()) if isinstance(raw_sessions, Mapping) else None
        return await asyncio.to_thread(
            enforce_anchor_policy,
            req,
            target,
            resolver,
            mgr,
            agent_name=agent_name,
            head_cache=head_cache,
            session_snapshot=snapshot,
        )
    return enforce_anchor_policy(
        req, target, resolver, mgr, agent_name=agent_name, head_cache=head_cache,
    )
