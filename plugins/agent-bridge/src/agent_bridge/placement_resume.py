"""Resume placement ownership restoration and pre-lock live-session canonicalization."""

from __future__ import annotations

import json as _json
import os as _os
import time
import uuid as _uuid
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Literal

from .db_core import LIVE_SESSION_STALE_SECONDS, live_session_is_fresh

if TYPE_CHECKING:
    import sqlite3

    from .session_manager import SessionManager


def _is_descendant_of_any(path_key: str | None, target_keys: frozenset[str]) -> bool:
    """Pure string check: True if ``path_key`` lies strictly beneath any key in ``target_keys``."""
    if not path_key or not target_keys:
        return False
    sep = _os.sep
    for root in target_keys:
        if not root:
            continue
        prefix = root if root.endswith(sep) else root + sep
        if path_key.startswith(prefix):
            return True
    return False


def prepare_live_session_canonical_cwds(
    db: Any,
    *,
    local_machine: str | None = None,
    foreign_machines: frozenset[str] | None = None,
    target_keys: frozenset[str] = frozenset(),
) -> dict[str, str]:
    """Resolve canonical paths OUTSIDE DB locks for local live_sessions lacking canonical_cwd
    or lying beneath ``target_keys`` (detecting post-registration Git repo initialization)."""
    from .placement_admission import (
        canonical_placement_dir,
        is_local_machine_name,
        lexical_path_key,
        local_machine_key,
    )

    if db is None:
        return {}
    local_host = (
        local_machine
        if isinstance(local_machine, str) and local_machine.strip()
        else local_machine_key(fallback_machine=getattr(db, "_local_machine", None))
    )
    foreign_hosts = (
        foreign_machines
        if foreign_machines is not None
        else frozenset(getattr(db, "_foreign_machine_keys", frozenset()))
    )
    try:
        cols = {
            r[1] if not isinstance(r, Mapping) else r["name"]
            for r in db.execute_read("PRAGMA table_info(live_sessions)")
        }
        has_canon = "canonical_cwd" in cols
        canon_col = "canonical_cwd" if has_canon else "NULL AS canonical_cwd"
        where = (
            "venue IS NULL AND cwd IS NOT NULL"
            if (target_keys or not has_canon)
            else "venue IS NULL AND cwd IS NOT NULL AND canonical_cwd IS NULL"
        )
        rows = db.execute_read(
            f"SELECT session_id, cwd, {canon_col}, machine FROM live_sessions WHERE {where}"
        )
    except Exception:
        return {}
    cache: dict[str, tuple[str, str]] = getattr(db, "_legacy_live_cwd_cache", None) or {}
    db._legacy_live_cwd_cache = cache
    local_uncached_ids: set[str] = set()
    overrides: dict[str, str] = {}
    for row in rows:
        sid = row["session_id"]
        raw_cwd = row["cwd"]
        if not sid or not raw_cwd:
            continue
        if not is_local_machine_name(row["machine"], local_host, foreign_machines=foreign_hosts):
            continue
        stored_canon = row["canonical_cwd"]
        if stored_canon is not None:
            # Only refresh persisted canonical_cwd when potentially overlapping target_keys.
            if (
                _is_descendant_of_any(lexical_path_key(raw_cwd), target_keys)
                or _is_descendant_of_any(lexical_path_key(stored_canon), target_keys)
            ):
                fresh = canonical_placement_dir(raw_cwd)
                if fresh:
                    overrides[sid] = fresh
            continue
        local_uncached_ids.add(sid)
        needs_refresh = _is_descendant_of_any(lexical_path_key(raw_cwd), target_keys)
        cached = cache.get(sid)
        if not needs_refresh and cached is not None and cached[0] == raw_cwd:
            canon: str | None = cached[1]
        else:
            canon = canonical_placement_dir(raw_cwd)
            if canon:
                cache[sid] = (raw_cwd, canon)
        if canon:
            overrides[sid] = canon
    for stale_sid in set(cache) - local_uncached_ids:
        cache.pop(stale_sid, None)
    return overrides


def prepare_managed_session_canonical_dirs(
    db: Any, *, target_keys: frozenset[str] = frozenset(),
) -> dict[str, frozenset[str]]:
    """Resolve canonical checkout/realpath keys OUTSIDE DB locks for uncached legacy managed sessions
    and any persisted session lying beneath ``target_keys`` (detecting topology changes)."""
    from .db_end_retirement import retirement_held_sql
    from .placement_admission import _dir_keys, lexical_path_key

    if db is None:
        return {}
    retained_pred = (
        db._retained_recovery_held_predicate()
        if hasattr(db, "_retained_recovery_held_predicate")
        else "0"
    )
    persisted_filter = (
        ""
        if target_keys
        else (
            "AND (config_json IS NULL OR json_valid(config_json) != 1 "
            "OR json_extract(config_json, '$.placement_dir') IS NULL)"
        )
    )
    try:
        rows = db.execute_read(
            "SELECT id, target_dir, "
            "CASE WHEN json_valid(config_json) = 1 "
            "THEN json_extract(config_json, '$.placement_dir') ELSE NULL END AS pdir "
            "FROM sessions "
            "WHERE target_type = 'local' AND target_dir IS NOT NULL "
            "AND ("
            "(status != 'ended' "
            "AND (successor_id IS NULL "
            "OR status IN ('created', 'starting', 'running', 'idle') "
            "OR (json_valid(config_json) = 1 "
            "AND json_extract(config_json, '$.placement_reactivated') = 1))) "
            "OR runtime_custody_json IS NOT NULL "
            f"OR ({retained_pred}) "
            f"OR {retirement_held_sql('')} "
            "OR EXISTS (SELECT 1 FROM turns WHERE turns.session_id = sessions.id "
            "AND turns.runtime_custody_json IS NOT NULL)"
            ") "
            f"{persisted_filter}",
        )
    except Exception:
        return {}
    cache: dict[str, tuple[str, frozenset[str]]] = getattr(db, "_legacy_dir_keys_cache", None) or {}
    db._legacy_dir_keys_cache = cache
    live_ids: set[str] = set()
    overrides: dict[str, frozenset[str]] = {}
    for row in rows:
        sid = row["id"]
        raw_dir = row["target_dir"]
        if not sid or not raw_dir:
            continue
        pdir = row["pdir"]
        if pdir is not None:
            if (
                _is_descendant_of_any(lexical_path_key(raw_dir), target_keys)
                or _is_descendant_of_any(lexical_path_key(pdir), target_keys)
            ):
                fresh_keys = _dir_keys(raw_dir)
                if fresh_keys:
                    overrides[sid] = fresh_keys
            continue
        live_ids.add(sid)
        needs_refresh = _is_descendant_of_any(lexical_path_key(raw_dir), target_keys)
        cached = cache.get(sid)
        if not needs_refresh and cached is not None and cached[0] == raw_dir:
            keys = cached[1]
        else:
            keys = _dir_keys(raw_dir)
            cache[sid] = (raw_dir, keys)
        if keys:
            overrides[sid] = keys
    for stale_sid in set(cache) - live_ids:
        cache.pop(stale_sid, None)
    return overrides


def fence_stale_live_sessions_in_tx(
    conn: Any,
    *,
    worktree_id: str | None,
    dir_keys: frozenset[str],
    exclude: set[str],
    local_machine: str | None,
    foreign_machines: frozenset[str] = frozenset(),
    live_canonical_overrides: Mapping[str, str] | None = None,
) -> None:
    """Mark stale local CLI rows at this placement ``taken-over`` inside the admission tx."""
    from .placement_admission import (
        _is_local_live_row,
        _live_session_rows,
        lexical_path_key,
    )

    if not worktree_id and not dir_keys:
        return
    overrides = live_canonical_overrides or {}
    for row in _live_session_rows(conn, where="status != 'taken-over'"):
        sid = row["session_id"]
        if sid in exclude or not _is_local_live_row(
            dict(row), local_machine, foreign_machines=foreign_machines,
        ):
            continue
        row_dirs = {
            d
            for d in (
                lexical_path_key(row["cwd"]),
                lexical_path_key(row["canonical_cwd"]),
                lexical_path_key(overrides.get(sid)),
            )
            if d is not None
        }
        if (worktree_id and row["worktree_id"] == worktree_id) or (
            dir_keys and bool(row_dirs & dir_keys)
        ):
            conn.execute(
                "UPDATE live_sessions SET status='taken-over' WHERE session_id=?",
                (sid,),
            )


def make_pre_plugin_placement_check(
    manager: SessionManager,
    *,
    exclude_session_ids: tuple[str, ...],
    placement_anchor_dir: str | None,
    allow_additional_anchor: bool,
    agent_name: str | None,
    head_cache: dict[str, Any] | None = None,
) -> Any:
    """Return an awaitable pre-plugin-preparation callback checking resolved checkout placement."""
    from .placement_locality import check_placement_before_start_async

    async def _check(target: Any, work_dir: str | None) -> None:
        if work_dir and not target.explicit_cwd and not placement_anchor_dir:
            await check_placement_before_start_async(
                manager,
                target,
                exclude_session_ids=exclude_session_ids,
                placement_anchor_dir=placement_anchor_dir,
                allow_additional_anchor=allow_additional_anchor,
                agent_name=agent_name,
                resolved_dir=work_dir,
                head_cache=head_cache,
            )

    return _check


async def prepare_local_launch_guarded(
    manager: SessionManager,
    target: Any,
    session_id: str,
    *,
    exclude_session_ids: tuple[str, ...],
    placement_anchor_dir: str | None,
    allow_additional_anchor: bool,
    agent_name: str | None,
    head_cache: dict[str, Any] | None = None,
) -> Any:
    """Invoke ``local_launch_preparation.prepare`` with pre-plugin placement admission."""
    import inspect

    from .local_launch_preparation import prepare

    pre_plugin_check = make_pre_plugin_placement_check(
        manager,
        exclude_session_ids=exclude_session_ids,
        placement_anchor_dir=placement_anchor_dir,
        allow_additional_anchor=allow_additional_anchor,
        agent_name=agent_name,
        head_cache=head_cache,
    )
    try:
        sig = inspect.signature(prepare)
        accepts_hook = (
            "before_plugin_preparation" in sig.parameters
            or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        )
    except (TypeError, ValueError):
        accepts_hook = False
    if accepts_hook:
        prepared = await prepare(target, session_id, before_plugin_preparation=pre_plugin_check)
    else:
        prepared = await prepare(target, session_id)
    if getattr(prepared, "cwd", None):
        await pre_plugin_check(target, prepared.cwd)
    return prepared


def _require_resume_retirement_clear(
    conn: sqlite3.Connection, *, session_id: str, worktree_id: str | None,
    ownership_keys: tuple[str | None, str | None, str | None], dir_keys: frozenset[str],
    managed_overrides: dict[str, frozenset[str]],
) -> None:
    from .db_end_retirement import retirement_held_sql
    from .placement_admission import PlacementAdmissionError, lexical_path_key

    retained = retirement_held_sql()
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='exact_end_legacy_guard'",
    ).fetchone() is not None:
        retained = f"({retained} OR EXISTS (SELECT 1 FROM exact_end_legacy_guard g WHERE g.session_id=s.id))"
    for row in conn.execute(
        "SELECT s.id, s.target_dir, "
        "CASE WHEN json_valid(s.config_json) THEN json_extract(s.config_json, '$.placement_dir') END AS pdir, "
        "CASE WHEN json_valid(s.target_json) THEN json_extract(s.target_json, '$.worktree_id') END AS wid, "
        "EXISTS (SELECT 1 FROM worktree_ownership w WHERE w.session_id=s.id AND w.worktree_id IN (?,?,?)) AS owns "
        f"FROM sessions s WHERE {retained} AND (s.id=? OR s.target_type='local')",
        (*ownership_keys, session_id),
    ):
        held_dirs = {
            key for key in (lexical_path_key(row["target_dir"]), lexical_path_key(row["pdir"])) if key is not None
        } | set(managed_overrides.get(row["id"], ()))
        if row["id"] == session_id:
            raise PlacementAdmissionError(
                "worktree-retirement-pending", "Finish the exact end before resuming the session",
                existing_session_id=session_id,
            )
        if row["owns"] or (worktree_id and row["wid"] == worktree_id) or held_dirs & dir_keys:
            raise PlacementAdmissionError(
                "worktree-retirement-pending", "Finish the exact end before resuming into the held placement",
                worktree_id=worktree_id, existing_session_id=row["id"],
            )


def restore_placement_ownership_for_resume(
    manager: SessionManager,
    session: Any,
    *,
    now: float | None = None,
) -> None:
    """Atomically verify no competing CLI occupies a local placement and restore its reservation."""
    from .db_end_retirement import retirement_held_sql
    from .placement_admission import (
        PlacementAdmissionError,
        _dir_keys,
        _is_local_live_row,
        _live_session_rows,
        _manager_foreign_machines,
        _manager_local_machine,
        canonical_placement_dir,
        dir_ownership_key,
        lexical_path_key,
    )

    ts = time.time() if now is None else now
    target = session.target
    prior_val = getattr(getattr(session, "status", None), "value", None)
    if getattr(target, "type", None) != "local":
        if prior_val != "idle":
            manager.db.update_session_status(session.session_id, "starting", ts)
        return

    row = manager.db.get_session(session.session_id)
    placement_dir: str | None = None
    allow_additional = False
    has_anchor_dir = False
    if row and row.get("config_json"):
        try:
            cfg_obj = _json.loads(row["config_json"])
            if isinstance(cfg_obj, dict):
                raw_dir = cfg_obj.get("placement_dir")
                if isinstance(raw_dir, str) and raw_dir.strip():
                    placement_dir = raw_dir
                allow_additional = bool(cfg_obj.get("allow_additional_anchor"))
                has_anchor_dir = bool(cfg_obj.get("placement_anchor_dir"))
        except ValueError:
            pass
    worktree_id = getattr(target, "worktree_id", None)
    from .singleton_anchor import repo_name_from_anchor_key

    is_anchor_session = has_anchor_dir or (
        isinstance(worktree_id, str) and repo_name_from_anchor_key(worktree_id) is not None
    )
    persisted_dir = row.get("target_dir") if row else None
    exec_dir: str | None = None
    if (
        getattr(target, "explicit_cwd", False)
        or (not getattr(target, "uses_worktree_owner", False) and not worktree_id)
    ):
        exec_dir = target.cwd or persisted_dir
    elif worktree_id:
        exec_dir = persisted_dir or target.cwd
    elif isinstance(persisted_dir, str) and persisted_dir.strip() not in ("", "."):
        exec_dir = persisted_dir
    elif isinstance(target.cwd, str) and target.cwd.strip() not in ("", "."):
        exec_dir = target.cwd
    effective_dir = exec_dir or placement_dir
    canonical_dir = canonical_placement_dir(effective_dir) if effective_dir else None
    stored_canonical = canonical_placement_dir(placement_dir) if placement_dir else None
    dir_keys = _dir_keys(effective_dir) | (_dir_keys(placement_dir) if placement_dir else frozenset())
    canon_dir_owner = dir_ownership_key(canonical_dir) if canonical_dir else None
    stored_dir_owner = (
        dir_ownership_key(stored_canonical)
        if stored_canonical and stored_canonical != canonical_dir
        else None
    )
    local_host = _manager_local_machine(manager)
    foreign_hosts = _manager_foreign_machines(manager)
    live_overrides = prepare_live_session_canonical_cwds(
        manager.db,
        local_machine=local_host,
        foreign_machines=foreign_hosts,
        target_keys=dir_keys,
    )
    managed_overrides = prepare_managed_session_canonical_dirs(
        manager.db, target_keys=dir_keys,
    )
    exclude = {
        sid for sid in (session.session_id, getattr(session, "acp_session_id", None))
        if sid
    }
    with manager.db._runtime_transaction(write=True, membership=True) as conn:
        _require_resume_retirement_clear(
            conn, session_id=session.session_id, worktree_id=worktree_id,
            ownership_keys=(worktree_id, canon_dir_owner, stored_dir_owner),
            dir_keys=dir_keys, managed_overrides=managed_overrides,
        )
        if not allow_additional and (worktree_id or dir_keys):
            for lrow in _live_session_rows(conn):
                lrow_dict = dict(lrow)
                if (
                    lrow["session_id"] in exclude
                    or not _is_local_live_row(lrow_dict, local_host, foreign_machines=foreign_hosts)
                    or not live_session_is_fresh(lrow_dict, ts, LIVE_SESSION_STALE_SECONDS)
                ):
                    continue
                if worktree_id and lrow["worktree_id"] == worktree_id:
                    raise PlacementAdmissionError(
                        "placement_assigned",
                        f"Workspace {worktree_id} has a live session ({lrow['session_id']}); "
                        "cannot resume while it is active",
                        worktree_id=worktree_id,
                        existing_session_id=lrow["session_id"],
                    )
                lrow_dirs = {
                    d
                    for d in (
                        lexical_path_key(lrow["cwd"]),
                        lexical_path_key(lrow["canonical_cwd"]),
                        lexical_path_key(live_overrides.get(lrow["session_id"])),
                    )
                    if d is not None
                }
                if dir_keys and bool(lrow_dirs & dir_keys):
                    raise PlacementAdmissionError(
                        "placement_assigned",
                        f"Directory {canonical_dir or placement_dir} has a live session "
                        f"({lrow['session_id']}); cannot resume while it is active",
                        worktree_id=lrow["worktree_id"] or worktree_id,
                        existing_session_id=lrow["session_id"],
                    )
            for key in (worktree_id, canon_dir_owner, stored_dir_owner):
                if not key:
                    continue
                holder = conn.execute(
                    "SELECT wo.session_id FROM worktree_ownership wo "
                    "JOIN sessions s ON s.id = wo.session_id "
                    "WHERE wo.worktree_id = ? "
                    f"AND (s.status IN ('created', 'starting', 'running', 'idle') OR {retirement_held_sql()})",
                    (key,),
                ).fetchone()
                if holder is not None and holder["session_id"] not in exclude:
                    raise PlacementAdmissionError(
                        "placement_assigned",
                        f"Placement {key} is currently active under session {holder['session_id']}",
                        worktree_id=worktree_id,
                        existing_session_id=holder["session_id"],
                    )
            if dir_keys:
                for mrow in conn.execute(
                    "SELECT id, target_dir, "
                    "CASE WHEN json_valid(config_json) = 1 "
                    "THEN json_extract(config_json, '$.placement_dir') ELSE NULL END AS pdir, "
                    "CASE WHEN json_valid(config_json) = 1 "
                    "AND json_extract(config_json, '$.allow_additional_anchor') = 1 "
                    "THEN 1 ELSE 0 END AS is_additional "
                    "FROM sessions WHERE target_type = 'local' "
                    f"AND (status IN ('created', 'starting', 'running', 'idle') OR {retirement_held_sql('')}) "
                    "AND (target_dir IS NOT NULL OR (json_valid(config_json) = 1 "
                    "AND json_extract(config_json, '$.placement_dir') IS NOT NULL))",
                ).fetchall():
                    msid = mrow["id"]
                    if msid in exclude:
                        continue
                    if is_anchor_session and mrow["is_additional"]:
                        continue
                    mrow_dirs = {
                        d for d in (lexical_path_key(mrow["target_dir"]), lexical_path_key(mrow["pdir"]))
                        if d is not None
                    } | set(managed_overrides.get(msid, frozenset()))
                    if bool(mrow_dirs & dir_keys):
                        raise PlacementAdmissionError(
                            "placement_assigned",
                            f"Directory {canonical_dir or placement_dir} is currently active under session {msid}",
                            worktree_id=worktree_id,
                            existing_session_id=msid,
                        )
        if prior_val != "idle":
            conn.execute(
                "UPDATE sessions SET status='starting', pid=NULL, updated_at=? WHERE id=?",
                (ts, session.session_id),
            )
        cur_row = conn.execute(
            "SELECT successor_id, config_json FROM sessions WHERE id=?",
            (session.session_id,),
        ).fetchone()
        rebind_dir = bool(canonical_dir and stored_canonical and canonical_dir != stored_canonical)
        if cur_row is not None and (cur_row["successor_id"] or rebind_dir):
            cfg_dict: dict[str, Any] = {}
            raw_cfg = cur_row["config_json"]
            if isinstance(raw_cfg, str) and raw_cfg:
                try:
                    parsed_cfg = _json.loads(raw_cfg)
                    if isinstance(parsed_cfg, dict):
                        cfg_dict = parsed_cfg
                except ValueError:
                    cfg_dict = {}
            if cur_row["successor_id"]:
                cfg_dict["placement_reactivated"] = True
                cfg_dict["placement_assigned"] = True
            if canonical_dir and (rebind_dir or not cfg_dict.get("placement_dir")):
                cfg_dict["placement_dir"] = canonical_dir
            conn.execute(
                "UPDATE sessions SET config_json=?, updated_at=? WHERE id=?",
                (_json.dumps(cfg_dict), ts, session.session_id),
            )
        if not allow_additional:
            fence_stale_live_sessions_in_tx(
                conn,
                worktree_id=worktree_id,
                dir_keys=dir_keys,
                exclude=exclude,
                local_machine=local_host,
                foreign_machines=foreign_hosts,
                live_canonical_overrides=live_overrides,
            )
            if stored_dir_owner:
                conn.execute(
                    "DELETE FROM worktree_ownership WHERE worktree_id=? AND session_id=?",
                    (stored_dir_owner, session.session_id),
                )
            if worktree_id:
                conn.execute(
                    "INSERT OR REPLACE INTO worktree_ownership "
                    "(worktree_id, session_id, reserved_at, updated_at) VALUES (?, ?, ?, ?)",
                    (worktree_id, session.session_id, ts, ts),
                )
            if canon_dir_owner:
                conn.execute(
                    "INSERT OR REPLACE INTO worktree_ownership "
                    "(worktree_id, session_id, reserved_at, updated_at) VALUES (?, ?, ?, ?)",
                    (canon_dir_owner, session.session_id, ts, ts),
                )


class _ResumePlacementGuard:
    """Restore local placement ownership before reattach/respawn; release on failure."""

    def __init__(
        self,
        manager: SessionManager,
        session: Any,
        *,
        v2_actor: Any | None = None,
    ) -> None:
        self._manager = manager
        self._session = session
        self._v2_actor = v2_actor
        self._prior_status = getattr(session, "status", None)
        self._had_prior_row = False
        self._prior_config_json: str | None = None

    def _v2_launch_uncertain_or_active(self, exc: BaseException) -> bool:
        """Return True if a Core V2 Host was launched/reattached or outcome is uncertain."""
        import asyncio as _asyncio
        from .core_v2.transports import LaunchOriginUnconfirmed

        actor = self._v2_actor
        if actor is None:
            return False
        if isinstance(exc, (_asyncio.CancelledError, LaunchOriginUnconfirmed)):
            return True
        if (
            getattr(actor, "driver", None) is not None or getattr(actor, "reattached_host", False)
            or getattr(actor, "_unclosed_reconnects", None)
        ):
            return True
        snap_fn = getattr(actor, "snapshot", None)
        if callable(snap_fn):
            try:
                snap = snap_fn()
                if getattr(snap, "launch_id", None) is not None:
                    return True
            except Exception:
                return True
        return False

    def __enter__(self) -> _ResumePlacementGuard:
        prior_row = self._manager.db.get_session(self._session.session_id)
        if prior_row is not None:
            self._had_prior_row = True
            self._prior_config_json = prior_row.get("config_json")
        restore_placement_ownership_for_resume(self._manager, self._session)
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Literal[False]:
        if exc_type is not None:
            from .session_state import publish
            from .session_status import SessionStatus

            if self._v2_launch_uncertain_or_active(exc):
                return False
            if getattr(self._session, "_pending_teardown", None) is not None:
                return False
            if self._prior_status == SessionStatus.IDLE and self._session.status == SessionStatus.IDLE:
                try:
                    self._manager.db.update_session_status(
                        self._session.session_id, SessionStatus.IDLE.value, time.time(),
                    )
                except Exception:
                    pass
                return False
            if self._session.status not in (SessionStatus.IDLE, SessionStatus.RUNNING):
                try:
                    self._manager.db.release_worktree_ownership(session_id=self._session.session_id)
                except Exception:
                    pass
                if self._had_prior_row:
                    try:
                        self._manager.db.execute_write(
                            "UPDATE sessions SET config_json=? WHERE id=?",
                            (self._prior_config_json, self._session.session_id),
                        )
                    except Exception:
                        pass
                restore_st = (
                    self._prior_status
                    if isinstance(self._prior_status, SessionStatus)
                    and self._prior_status in (SessionStatus.STOPPED, SessionStatus.FAILED)
                    else SessionStatus.STOPPED
                )
                try:
                    publish(self._session, status=restore_st)
                    self._manager.db.update_session_status(
                        self._session.session_id, restore_st.value, time.time(),
                    )
                except Exception:
                    pass
        return False


def resume_placement_guard(manager: SessionManager, session: Any) -> _ResumePlacementGuard:
    """Context manager restoring local placement ownership across both reattach and respawn."""
    return _ResumePlacementGuard(manager, session)


def handoff_anchor_kwargs(db: Any, session: Any) -> dict[str, Any]:
    """Preserve a break-glass anchor predecessor's admission scope across handoff."""
    from .placement_admission import norm_path
    from .singleton_anchor import repo_name_from_anchor_key

    target = getattr(session, "target", None)
    if getattr(target, "type", None) != "local":
        return {}
    row = db.get_session(session.session_id) if db is not None else None
    anchor_dir: str | None = None
    allow_additional = False
    if row and row.get("config_json"):
        try:
            cfg_obj = _json.loads(row["config_json"])
            if isinstance(cfg_obj, dict):
                raw_anc = cfg_obj.get("placement_anchor_dir")
                if isinstance(raw_anc, str) and raw_anc.strip():
                    anchor_dir = norm_path(raw_anc)
                allow_additional = bool(cfg_obj.get("allow_additional_anchor"))
        except ValueError:
            pass
    if anchor_dir is None and repo_name_from_anchor_key(getattr(target, "worktree_id", None) or "") is not None:
        anchor_dir = norm_path(getattr(target, "cwd", None))
    if anchor_dir is None:
        return {}
    return {
        "placement_anchor_dir": anchor_dir,
        "allow_additional_anchor": allow_additional,
    }


async def reserve_v2_local_placement(
    facade: Any,
    target: Any,
    *,
    agent_name: str | None,
    caller_id: str | None,
    caller_session_id: str | None,
    placement_anchor_dir: str | None,
    allow_additional_anchor: bool,
    existing_session_id: str | None = None,
    head_cache: dict[str, Any] | None = None,
) -> str:
    """Atomically admit and reserve a local placement for a new keyed ``core_v2`` session."""
    from dataclasses import replace as _replace

    from .placement_admission import PlacementAdmissionError, _dir_keys, start_placement_kwargs
    from .placement_locality import (
        check_placement_before_start_async, create_session_async,
        v2_record_dir_keys, v2_record_is_superseded_inactive,
    )

    exclude = (existing_session_id,) if existing_session_id else ()
    legacy = getattr(facade, "_legacy", None)
    if legacy is not None:
        await check_placement_before_start_async(
            legacy,
            target,
            exclude_session_ids=exclude,
            placement_anchor_dir=placement_anchor_dir,
            allow_additional_anchor=allow_additional_anchor,
            agent_name=agent_name,
            head_cache=head_cache,
        )
    db = facade._legacy_db()
    target_keys = _dir_keys(placement_anchor_dir or target.cwd)
    if not allow_additional_anchor:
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
    sid = existing_session_id or f"v2-{_uuid.uuid4().hex[:12]}"
    if db is not None and legacy is not None and db.get_session(sid) is None:
        venue = dict(target.venue) if isinstance(target.venue, dict) else {}
        venue["_core_v2_owned"] = True
        shadow = _replace(target, venue=venue)
        p_kwargs = start_placement_kwargs(
            legacy,
            target,
            prepared_local_cwd=target.cwd,
            placement_anchor_dir=placement_anchor_dir,
            allow_additional_anchor=allow_additional_anchor,
            replace_session_id=existing_session_id,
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
    return sid


def v2_resume_placement_guard(facade: Any, record: Any, *, actor: Any | None = None) -> Any:
    """Context manager checking placement and restoring ownership before Core V2 resume/retry."""
    import contextlib
    from types import SimpleNamespace

    from .core_v2.session_view import STATE_TO_STATUS, deserialize_spawn_target

    legacy = getattr(facade, "_legacy", None)
    db = facade._legacy_db() if hasattr(facade, "_legacy_db") else None
    if legacy is None or db is None:
        return contextlib.nullcontext()
    target = deserialize_spawn_target(record.metadata.get("target"), record.cwd)
    if getattr(target, "type", None) != "local":
        return contextlib.nullcontext()
    facade._ensure_db_session_row(db, record, record.session_id)
    adapter = SimpleNamespace(
        session_id=record.session_id,
        target=target,
        status=STATE_TO_STATUS[record.state],
        acp_session_id=record.acp_session_id,
    )
    return _ResumePlacementGuard(legacy, adapter, v2_actor=actor)


def find_descendant_active_managed_overlaps(
    db: Any,
    canonical_dir: str | None,
    *,
    now: float | None = None,
) -> list[tuple[str, str]]:
    """Return ``[(session_id, target_dir), ...]`` for active local managed sessions
    whose persisted placement lies strictly beneath ``canonical_dir`` and now
    resolves to ``canonical_dir`` after a Git checkout-topology change.

    Runs OUTSIDE DB write locks with bounded TTL + active-membership caching;
    callers validate liveness and ``target_dir`` inside their write transaction.
    """
    from .placement_admission import _dir_keys, lexical_path_key

    if db is None or not canonical_dir:
        return []
    canon_key = lexical_path_key(canonical_dir)
    if not canon_key:
        return []
    target_keys = frozenset({canon_key})
    try:
        rows = db.execute_read(
            "SELECT id, target_dir, "
            "CASE WHEN json_valid(config_json) = 1 "
            "THEN json_extract(config_json, '$.placement_dir') ELSE NULL END AS pdir "
            "FROM sessions "
            "WHERE target_type = 'local' AND target_dir IS NOT NULL "
            "AND status IN ('created', 'starting', 'running', 'idle')",
        )
    except Exception:
        return []
    candidates: list[tuple[str, str]] = []
    for row in rows:
        sid = row["id"]
        raw_dir = row["target_dir"]
        if not sid or not raw_dir:
            continue
        raw_key = lexical_path_key(raw_dir)
        pdir_key = lexical_path_key(row["pdir"])
        if (
            (raw_key == canon_key and pdir_key != canon_key)
            or _is_descendant_of_any(raw_key, target_keys)
            or _is_descendant_of_any(pdir_key, target_keys)
        ):
            candidates.append((str(sid), str(raw_dir)))
    if not candidates:
        return []
    ts = time.time() if now is None else float(now)
    cache_key = (canon_key, tuple(sorted(candidates)))
    cache: dict[tuple[str, tuple[tuple[str, str], ...]], tuple[float, list[tuple[str, str]]]] = (
        getattr(db, "_descendant_overlap_cache", None) or {}
    )
    db._descendant_overlap_cache = cache
    cached = cache.get(cache_key)
    if cached is not None and 0.0 <= (ts - cached[0]) < 60.0:
        return list(cached[1])
    matches = [
        (sid, raw_dir)
        for sid, raw_dir in candidates
        if canon_key in _dir_keys(raw_dir)
    ]
    if len(cache) >= 256:
        cache.clear()
    cache[cache_key] = (ts, matches)
    return list(matches)


async def start_v2_session_guarded(
    facade: Any,
    target: Any,
    *,
    creation_key: str,
    effective_caller: str,
    agent_name: str | None,
    caller_session_id: str | None,
    mcp_servers: list[dict[str, Any]] | None,
    copilot_args: list[str] | None,
    env_overrides: dict[str, str] | None,
    caller_owner_ref: str | None,
    model: str | None,
    effort: str | None,
    prompt_meta: dict[str, Any],
    placement_anchor_dir: str | None,
    allow_additional_anchor: bool,
    existing_session_id: str | None = None,
) -> Any:
    """Reserve local placement, launch a keyed Core V2 session, and clean up unrecorded prelaunch refusals."""
    import contextlib

    from .acquisition_contract import AcquisitionRefused
    from .core_v2.operations import OperationConflictError

    inflight: dict[str, int] = facade.__dict__.setdefault("_v2_guarded_start_inflight", {})
    reserved_sid: str | None = None
    if target.type == "local":
        head_cache: dict[str, Any] = {}
        legacy = getattr(facade, "_legacy", None)
        if legacy is not None:
            from .placement_admission import check_placement_before_start
            from .placement_locality import verify_stale_cli_heads_async

            exclude = (existing_session_id,) if existing_session_id else ()
            stale_heads = check_placement_before_start(
                legacy, target, exclude_session_ids=exclude, placement_anchor_dir=placement_anchor_dir,
                allow_additional_anchor=allow_additional_anchor, agent_name=agent_name,
                head_cache=head_cache, defer_head_check=True,
            )
            if stale_heads:
                await verify_stale_cli_heads_async(stale_heads, head_cache=head_cache)
        reserved_sid = await reserve_v2_local_placement(
            facade,
            target,
            agent_name=agent_name,
            caller_id=effective_caller,
            caller_session_id=caller_session_id,
            placement_anchor_dir=placement_anchor_dir,
            allow_additional_anchor=allow_additional_anchor,
            existing_session_id=existing_session_id,
            head_cache=head_cache,
        )
        inflight[reserved_sid] = inflight.get(reserved_sid, 0) + 1
    succeeded = False
    resolved_sid: str | None = None
    try:
        session = await facade.start_session(
            target,
            agent_name=agent_name,
            caller_id=effective_caller,
            caller_session_id=caller_session_id,
            mcp_servers=mcp_servers,
            copilot_args=copilot_args,
            env_overrides=env_overrides,
            caller_owner_ref=caller_owner_ref,
            model=model,
            effort=effort,
            session_id=reserved_sid,
            creation_key=creation_key,
            use_core_v2=True,
            metadata=prompt_meta,
        )
        succeeded = True
        resolved_sid = session.session_id
    except (ValueError, OperationConflictError) as exc:
        raise AcquisitionRefused("creation_conflict", str(exc)) from exc
    finally:
        if reserved_sid is not None:
            remaining = inflight.get(reserved_sid, 1) - 1
            if remaining <= 0:
                inflight.pop(reserved_sid, None)
            else:
                inflight[reserved_sid] = remaining
            unused_reservation = (not succeeded) or (resolved_sid != reserved_sid)
            actors = getattr(facade, "_actors", None)
            has_actor = isinstance(actors, Mapping) and reserved_sid in actors
            is_starting_fn = getattr(facade, "_is_starting", None)
            starting = bool(callable(is_starting_fn) and is_starting_fn(reserved_sid))
            if (
                unused_reservation
                and remaining <= 0
                and facade._registry.get(reserved_sid) is None
                and not has_actor
                and not starting
                and (db := facade._legacy_db()) is not None
            ):
                with contextlib.suppress(Exception):
                    db.delete_session(reserved_sid, release_ownership=True)
    if resolved_sid is not None and resolved_sid == reserved_sid and (db := facade._legacy_db()) is not None:
        with contextlib.suppress(Exception):
            db.update_session_status(resolved_sid, "idle", time.time())
    return session






