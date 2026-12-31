"""Atomic placement admission and anchor-root break-glass enforcement."""

from __future__ import annotations

import json as _json
import os
import socket as socket
import sqlite3
import time
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from .agent_registry import _normalize_repo_basename
from .db_core import LIVE_SESSION_STALE_SECONDS, live_session_is_fresh
from .placement_locality import (
    _is_local_agent_config as _is_local_agent_config,
    _is_local_live_row as _is_local_live_row,
    _local_machine_aliases as _local_machine_aliases,
    _manager_foreign_machines as _manager_foreign_machines,
    _manager_local_machine as _manager_local_machine,
    _resolver_foreign_machines as _resolver_foreign_machines,
    is_local_machine_name as is_local_machine_name,
    local_machine_key as local_machine_key,
)
from .placement_resume import (
    prepare_live_session_canonical_cwds as prepare_live_session_canonical_cwds,
    prepare_managed_session_canonical_dirs as prepare_managed_session_canonical_dirs,
    restore_placement_ownership_for_resume as restore_placement_ownership_for_resume,
    resume_placement_guard as resume_placement_guard,
)
from .singleton_anchor import anchor_session_key, repo_name_from_anchor_key
from .db_end_retirement import retirement_held_sql

if TYPE_CHECKING:
    from .session_manager import SessionManager
    from .session_start_models import StartSessionRequest
    from .transport import SpawnTarget

CAPABILITY = "guarded_placement_admission"
AnchorBreakGlass = Literal["direct-anchor", "additional-anchor"]
_DIR_OWNERSHIP_PREFIX = "dir:"


_ACTIVE_SESSION_STATUSES = frozenset({"created", "starting", "running", "idle"})
_ACTIVE_OR_UNSUPERSEDED_SQL = (
    "(successor_id IS NULL OR status IN ('created', 'starting', 'running', 'idle') "
    "OR (json_valid(config_json) = 1 AND json_extract(config_json, '$.placement_reactivated') = 1) "
    f"OR {retirement_held_sql('')})"
)
_JOIN_ACTIVE_OR_UNSUPERSEDED_SQL = (
    "(s.successor_id IS NULL OR s.status IN ('created', 'starting', 'running', 'idle') "
    "OR (json_valid(s.config_json) = 1 AND json_extract(s.config_json, '$.placement_reactivated') = 1) "
    f"OR {retirement_held_sql()})"
)


def _config_flag(row: Mapping[str, Any] | None, key: str) -> bool:
    """Return True if persisted ``config_json`` has a truthy boolean flag ``key``."""
    if not row:
        return False
    raw = row.get("config_json")
    if not isinstance(raw, str) or key not in raw:
        return False
    try:
        parsed = _json.loads(raw)
    except ValueError:
        return False
    return isinstance(parsed, dict) and bool(parsed.get(key))


def _is_reactivated_row(row: Mapping[str, Any] | None) -> bool:
    """Return True if persisted ``config_json`` marks a reactivated predecessor assignment."""
    return _config_flag(row, "placement_reactivated")


class PlacementAdmissionError(ValueError):
    """Structured 409 refusal for occupied placements or unapproved anchor use."""

    def __init__(
        self, code: str, message: str, *, status_code: int = 409, **extra: Any,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.extra = {k: v for k, v in extra.items() if v is not None}

    def detail(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **self.extra}


def lexical_path_key(raw: str | None) -> str | None:
    """Pure string/lexical path key with zero filesystem syscalls (safe inside DB locks)."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    return os.path.normcase(os.path.normpath(raw))


def norm_path(raw: str | None) -> str | None:
    """Resolve symlinks and normalize a local path (call only OUTSIDE DB locks)."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    return os.path.normcase(os.path.realpath(raw))


def checkout_root(raw: str | None) -> str | None:
    """Return the innermost containing git repo/worktree root (respecting nested repos), outside DB locks."""
    resolved = norm_path(raw)
    if not resolved:
        return None
    p = Path(resolved)
    start = p if p.is_dir() else (p.parent if p.parent.is_dir() else None)
    if start is None:
        return None
    for candidate in (start, *start.parents):
        if (candidate / ".git").exists():
            return os.path.normcase(os.path.realpath(str(candidate)))
    return None


def canonical_placement_dir(raw: str | None) -> str | None:
    """Canonical placement directory: innermost git checkout root if inside git, else realpath."""
    return checkout_root(raw) or norm_path(raw)


def dir_ownership_key(canonical_dir: str | None) -> str | None:
    """Encode a canonical local directory key for ``worktree_ownership`` coordination."""
    if not canonical_dir:
        return None
    return f"{_DIR_OWNERSHIP_PREFIX}{canonical_dir}"


def load_repo_worktree_capabilities() -> dict[str, bool]:
    """Load normalized repo-name -> worktree capability map from ``repos.yaml`` once."""
    try:
        import yaml
    except ImportError:
        return {}
    from .install_paths import worktrees_registry_dir

    override = os.environ.get("AGENT_WORKTREES_REPOS_YAML")
    repos_path = (
        Path(override).expanduser()
        if override
        else worktrees_registry_dir() / "repos.yaml"
    )
    if not repos_path.exists():
        return {}
    try:
        repos_doc = yaml.safe_load(repos_path.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}
    repos = repos_doc.get("repos") if isinstance(repos_doc, dict) else None
    if not isinstance(repos, dict):
        return {}
    caps: dict[str, bool] = {}
    for key, value in repos.items():
        if not isinstance(value, dict):
            continue
        repo_class = str(value.get("class") or "").strip().lower()
        if repo_class in {"worktree", "knowledge"}:
            caps[_normalize_repo_basename(str(key))] = True
        elif repo_class in {"singleton", "reference"}:
            caps[_normalize_repo_basename(str(key))] = False
    return caps


def resolve_repo_worktree_capability(
    repo_name: str | None,
    *,
    repo_caps: Mapping[str, bool] | None = None,
) -> bool | None:
    """Resolve authoritative worktree capability from ``repos.yaml`` / ``projects.yaml``."""
    if not isinstance(repo_name, str) or not repo_name.strip():
        return None
    want = _normalize_repo_basename(repo_name)
    caps = repo_caps if repo_caps is not None else load_repo_worktree_capabilities()
    if want in caps:
        return caps[want]
    try:
        import yaml
    except ImportError:
        return None
    from .agent_registry_common import parse_worktree_capability
    from .agent_registry_topology import _projects_yaml_path

    projects_path = _projects_yaml_path()
    if projects_path.exists():
        try:
            proj_doc = yaml.safe_load(projects_path.read_text(encoding="utf-8")) or {}
        except Exception:
            proj_doc = {}
        projects = proj_doc.get("projects") if isinstance(proj_doc, dict) else None
        if isinstance(projects, dict):
            entry = projects.get(repo_name)
            if not isinstance(entry, dict):
                for key, value in projects.items():
                    if isinstance(value, dict) and _normalize_repo_basename(str(key)) == want:
                        entry = value
                        break
            if isinstance(entry, dict):
                if "supports_worktrees" in entry:
                    try:
                        parsed = parse_worktree_capability(entry.get("supports_worktrees"))
                    except ValueError:
                        parsed = None
                    if parsed is not None:
                        return parsed
                if entry.get("base_repo"):
                    return False
                return True
    return None


def start_placement_kwargs(
    manager: Any,
    target: SpawnTarget,
    *,
    prepared_local_cwd: str | None,
    placement_anchor_dir: str | None,
    allow_additional_anchor: bool,
    replace_session_id: str | None,
) -> dict[str, Any]:
    """Compute transactional placement arguments for ``Database.create_session``."""
    if target.type != "local":
        return {}
    resolved_dir: str | None = None
    if not placement_anchor_dir:
        if target.explicit_cwd or (not target.uses_worktree_owner and not target.worktree_id):
            resolved_dir = canonical_placement_dir(prepared_local_cwd or target.cwd)
        elif (
            prepared_local_cwd
            and repo_name_from_anchor_key(target.worktree_id or "") is None
        ):
            resolved_dir = canonical_placement_dir(prepared_local_cwd)
    return {
        "placement_worktree_id": target.worktree_id,
        "placement_explicit_dir": resolved_dir,
        "placement_anchor_dir": placement_anchor_dir,
        "allow_additional_anchor": allow_additional_anchor,
        "exclude_session_ids": (replace_session_id,) if replace_session_id else (),
        "local_machine": _manager_local_machine(manager),
    }


def _dir_keys(raw: str | None) -> frozenset[str]:
    """Return lexical + realpath + checkout-root keys computed outside DB locks for DB-only matching."""
    keys: set[str] = set()
    lex = lexical_path_key(raw)
    if lex:
        keys.add(lex)
    resolved = norm_path(raw)
    if resolved:
        keys.add(resolved)
    root = checkout_root(raw)
    if root:
        keys.add(root)
    return frozenset(keys)


def known_worktree_session_ids(mgr: Any, worktree_id: str) -> set[str]:
    """Return managed bridge IDs, native ACP IDs, and unconcluded local CLI IDs known for worktree_id."""
    known: set[str] = set()
    for session in mgr.list_sessions():
        sid = getattr(session, "session_id", None)
        if sid:
            known.add(sid)
        acp_id = getattr(session, "acp_session_id", None)
        if acp_id:
            known.add(acp_id)
    db = getattr(mgr, "db", None)
    if db is not None:
        local_host = _manager_local_machine(mgr)
        foreign_hosts = _manager_foreign_machines(mgr)
        exec_read = getattr(db, "execute_read", None)
        if callable(exec_read):
            try:
                rows = exec_read(
                    "SELECT session_id, machine, venue FROM live_sessions "
                    "WHERE worktree_id = ? AND status != 'taken-over'",
                    (worktree_id,),
                )
            except Exception:
                rows = []
            for row in rows:
                if not _is_local_live_row(dict(row), local_host, foreign_machines=foreign_hosts):
                    continue
                sid = row["session_id"]
                if isinstance(sid, str) and sid:
                    known.add(sid)
            from .db_live_session_aliases import durable_cli_assignment_session_ids

            known.update(
                durable_cli_assignment_session_ids(
                    db, worktree_id, local_machine=local_host, foreign_machines=foreign_hosts,
                )
            )
        else:
            list_live = getattr(db, "list_fresh_live_sessions", None)
            if callable(list_live):
                for live in list_live(worktree_id, now=time.time()):
                    if not _is_local_live_row(live, local_host, foreign_machines=foreign_hosts):
                        continue
                    sid = live.get("session_id")
                    if isinstance(sid, str) and sid:
                        known.add(sid)
    return known


def _iter_anchor_configs(resolver: Any) -> list[Any]:
    """Yield local AgentConfig entries from both ``resolver.agents`` and ``resolver.inventory_sources``."""
    if resolver is None:
        return []
    out: list[Any] = []
    for attr in ("agents", "inventory_sources"):
        mapping = getattr(resolver, attr, None)
        if isinstance(mapping, dict):
            out.extend(mapping.values())
    return out


def _find_anchor_by_repo(resolver: Any, repo_name: str) -> tuple[Any | None, str | None]:
    configs = _iter_anchor_configs(resolver)
    if not configs:
        return None, None
    want = _normalize_repo_basename(repo_name)
    for cfg in configs:
        if not _is_local_agent_config(resolver, cfg):
            continue
        names = {getattr(cfg, "name", None), getattr(cfg, "project", None)}
        if any(isinstance(n, str) and _normalize_repo_basename(n) == want for n in names):
            return cfg, getattr(cfg, "project", None) or getattr(cfg, "name", None) or repo_name
    return None, None


def _find_anchor_agent(
    resolver: Any, agent_name: str | None, target: SpawnTarget,
) -> tuple[Any | None, str | None]:
    """Return ``(agent_config, repo_name)`` if ``target`` points to a registered anchor root."""
    configs = _iter_anchor_configs(resolver)
    if not configs:
        return None, None
    agents = getattr(resolver, "agents", None)
    target_paths = {p for p in (norm_path(target.cwd), checkout_root(target.cwd)) if p}
    if agent_name and isinstance(agents, dict) and agent_name in agents:
        cfg = agents[agent_name]
        if _is_local_agent_config(resolver, cfg):
            cfg_norm = norm_path(getattr(cfg, "cwd", None))
            if cfg_norm and cfg_norm in target_paths:
                return cfg, getattr(cfg, "project", None) or getattr(cfg, "name", None) or agent_name
    if target_paths:
        for cfg in configs:
            if not _is_local_agent_config(resolver, cfg):
                continue
            cfg_norm = norm_path(getattr(cfg, "cwd", None))
            if cfg_norm and cfg_norm in target_paths:
                return cfg, getattr(cfg, "project", None) or getattr(cfg, "name", None)
    anchor_repo = repo_name_from_anchor_key(target.worktree_id or "")
    if anchor_repo:
        return _find_anchor_by_repo(resolver, anchor_repo)
    return None, None


def _live_session_rows(conn: sqlite3.Connection, *, where: str = "") -> list[sqlite3.Row]:
    """Read live_sessions rows with optional ``canonical_cwd`` (compatible with older DBs)."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(live_sessions)")}
    canon_expr = "canonical_cwd" if "canonical_cwd" in cols else "NULL AS canonical_cwd"
    clause = f" WHERE {where}" if where else ""
    return conn.execute(
        f"SELECT session_id, worktree_id, cwd, {canon_expr}, machine, venue, status, updated_at "
        f"FROM live_sessions{clause}",
    ).fetchall()


def _anchor_session_ids(
    conn: sqlite3.Connection,
    *,
    anchor_keys: frozenset[str],
    anchor_key: str | None,
    exclude: set[str],
    now: float,
    local_machine: str | None,
    foreign_machines: frozenset[str] = frozenset(),
    skip_additional_coresidents: bool = False,
    live_canonical_overrides: Mapping[str, str] | None = None,
    session_canonical_overrides: Mapping[str, frozenset[str]] | None = None,
) -> tuple[list[tuple[str, str]], list[str]]:
    """Return ``([(session_id, status), ...], [live_session_id, ...])`` using DB-only comparisons."""
    overrides = live_canonical_overrides or {}
    sess_overrides = session_canonical_overrides or {}
    managed: list[tuple[str, str]] = []
    for row in conn.execute(
        "SELECT id, status, target_dir, "
        "CASE WHEN json_valid(config_json) = 1 "
        "THEN json_extract(config_json, '$.placement_dir') ELSE NULL END AS pdir, "
        "CASE WHEN json_valid(config_json) = 1 "
        "AND json_extract(config_json, '$.allow_additional_anchor') = 1 "
        "THEN 1 ELSE 0 END AS is_additional, "
        "json_extract(target_json, '$.worktree_id') AS wid "
        f"FROM sessions WHERE status != 'ended' AND {_ACTIVE_OR_UNSUPERSEDED_SQL} AND target_type = 'local'",
    ).fetchall():
        sid = row["id"]
        if sid in exclude:
            continue
        if skip_additional_coresidents and row["is_additional"]:
            continue
        row_dirs = {
            d for d in (lexical_path_key(row["target_dir"]), lexical_path_key(row["pdir"]))
            if d is not None
        } | set(sess_overrides.get(sid, frozenset()))
        if (anchor_key and row["wid"] == anchor_key) or bool(row_dirs & anchor_keys):
            managed.append((sid, row["status"]))
    live: list[str] = []
    for row in _live_session_rows(conn):
        sid = row["session_id"]
        row_dict = dict(row)
        if (
            sid in exclude
            or not _is_local_live_row(row_dict, local_machine, foreign_machines=foreign_machines)
            or not live_session_is_fresh(row_dict, now, LIVE_SESSION_STALE_SECONDS)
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
        if (anchor_key and row["worktree_id"] == anchor_key) or bool(row_dirs & anchor_keys):
            live.append(sid)
    return managed, live


def _anchor_historical_session_ids(
    conn: sqlite3.Connection,
    *,
    anchor_keys: frozenset[str],
    anchor_key: str | None,
    exclude: set[str],
    session_canonical_overrides: Mapping[str, frozenset[str]] | None = None,
) -> list[str]:
    """Return all local anchor session IDs (including superseded/historical) for custody checks."""
    sess_overrides = session_canonical_overrides or {}
    matched: list[str] = []
    for row in conn.execute(
        "SELECT id, target_dir, "
        "CASE WHEN json_valid(config_json) = 1 "
        "THEN json_extract(config_json, '$.placement_dir') ELSE NULL END AS pdir, "
        "json_extract(target_json, '$.worktree_id') AS wid "
        "FROM sessions WHERE target_type = 'local'",
    ).fetchall():
        sid = row["id"]
        if sid in exclude:
            continue
        row_dirs = {
            d for d in (lexical_path_key(row["target_dir"]), lexical_path_key(row["pdir"]))
            if d is not None
        } | set(sess_overrides.get(sid, frozenset()))
        if (anchor_key and row["wid"] == anchor_key) or bool(row_dirs & anchor_keys):
            matched.append(sid)
    return matched


def assert_placement_free_in_tx(
    conn: sqlite3.Connection,
    *,
    worktree_id: str | None = None,
    explicit_dir: str | None = None,
    explicit_dir_keys: frozenset[str] = frozenset(),
    anchor_dir: str | None = None,
    anchor_dir_keys: frozenset[str] = frozenset(),
    allow_additional_anchor: bool = False,
    is_handoff_replacement: bool = False,
    require_no_anchor_custody: bool = False,
    exclude_session_ids: tuple[str, ...] = (),
    now: float | None = None,
    retained_recovery_predicate: str | None = None,
    local_machine: str | None = None,
    foreign_machines: frozenset[str] = frozenset(),
    live_canonical_overrides: Mapping[str, str] | None = None,
    session_canonical_overrides: Mapping[str, frozenset[str]] | None = None,
) -> None:
    """Atomically verify placement availability and custody using DB-only comparisons."""
    ts = time.time() if now is None else now
    exclude = {sid for sid in exclude_session_ids if sid}
    local_host = local_machine if local_machine is not None else local_machine_key()
    overrides = live_canonical_overrides or {}
    sess_overrides = session_canonical_overrides or {}
    eff_anchor_keys = anchor_dir_keys or (
        frozenset({anchor_dir}) if anchor_dir else frozenset()
    )
    eff_explicit_keys = explicit_dir_keys or (
        frozenset({explicit_dir}) if explicit_dir else frozenset()
    )

    if require_no_anchor_custody and eff_anchor_keys:
        from .db_end_retirement import retirement_held_sql

        anchor_k = worktree_id if worktree_id and repo_name_from_anchor_key(worktree_id) else None
        historical_anchor = _anchor_historical_session_ids(
            conn, anchor_keys=eff_anchor_keys, anchor_key=anchor_k,
            exclude=exclude, session_canonical_overrides=sess_overrides,
        )
        for sid in historical_anchor:
            pred = retained_recovery_predicate or "0"
            held = conn.execute(
                "SELECT 1 FROM sessions WHERE id=? AND "
                f"(runtime_custody_json IS NOT NULL OR ({pred}) OR ({retirement_held_sql('')})) "
                "UNION ALL SELECT 1 FROM turns WHERE session_id=? "
                "AND runtime_custody_json IS NOT NULL",
                (sid, sid),
            ).fetchone()
            if held is not None:
                raise PlacementAdmissionError(
                    "anchor_custody_held",
                    "Retained runtime or recovery custody blocks anchor break-glass creation",
                    existing_session_id=sid, worktree_id=worktree_id,
                )
        from .db_sessions import find_anchor_cli_custody_holder_in_tx

        cli_holder = find_anchor_cli_custody_holder_in_tx(
            conn, anchor_keys=eff_anchor_keys, anchor_key=anchor_k, exclude=exclude,
            local_machine=local_host, foreign_machines=foreign_machines, live_canonical_overrides=overrides,
        )
        if cli_holder is not None:
            raise PlacementAdmissionError(
                "anchor_custody_held",
                "Retained CLI inbox or handoff custody blocks anchor break-glass creation",
                existing_session_id=cli_holder, worktree_id=worktree_id,
            )

    if allow_additional_anchor:
        return

    if worktree_id:
        skip_additional = bool(eff_anchor_keys and is_handoff_replacement)
        for row in conn.execute(
            "SELECT id, status, "
            "CASE WHEN json_valid(config_json) = 1 "
            "AND json_extract(config_json, '$.allow_additional_anchor') = 1 "
            "THEN 1 ELSE 0 END AS is_additional FROM sessions "
            f"WHERE status != 'ended' AND {_ACTIVE_OR_UNSUPERSEDED_SQL} AND target_type = 'local' "
            "AND json_extract(target_json, '$.worktree_id') = ?",
            (worktree_id,),
        ).fetchall():
            if row["id"] not in exclude and not (skip_additional and row["is_additional"]):
                raise PlacementAdmissionError(
                    "placement_assigned",
                    f"Workspace {worktree_id} already has an assigned bridge ({row['id']}); "
                    "resume it or explicitly end it before creating another",
                    worktree_id=worktree_id,
                    existing_session_id=row["id"],
                    existing_status=row["status"],
                )
        for row in conn.execute(
            "SELECT wo.session_id FROM worktree_ownership wo "
            "JOIN sessions s ON s.id = wo.session_id "
            f"WHERE wo.worktree_id = ? AND s.status != 'ended' AND {_JOIN_ACTIVE_OR_UNSUPERSEDED_SQL}",
            (worktree_id,),
        ).fetchall():
            if row["session_id"] not in exclude:
                raise PlacementAdmissionError(
                    "placement_assigned",
                    f"Workspace {worktree_id} is currently owned by session {row['session_id']}; "
                    "resume it or explicitly end it before creating another",
                    worktree_id=worktree_id,
                    existing_session_id=row["session_id"],
                )
        for row in conn.execute(
            "SELECT session_id, machine, venue, status, updated_at "
            "FROM live_sessions WHERE worktree_id = ?",
            (worktree_id,),
        ).fetchall():
            row_dict = dict(row)
            if (
                row["session_id"] not in exclude
                and _is_local_live_row(row_dict, local_host, foreign_machines=foreign_machines)
                and live_session_is_fresh(row_dict, ts, LIVE_SESSION_STALE_SECONDS)
            ):
                raise PlacementAdmissionError(
                    "placement_assigned",
                    f"Workspace {worktree_id} has a live session ({row['session_id']}); "
                    "attach/resume it or end it before creating another",
                    worktree_id=worktree_id,
                    existing_session_id=row["session_id"],
                )

    if eff_explicit_keys and not eff_anchor_keys:
        for row in conn.execute(
            "SELECT id, status, target_dir, "
            "CASE WHEN json_valid(config_json) = 1 "
            "THEN json_extract(config_json, '$.placement_dir') ELSE NULL END AS pdir, "
            "json_extract(target_json, '$.worktree_id') AS wid, "
            "json_extract(target_json, '$.explicit_cwd') AS ecwd, "
            "CASE WHEN COALESCE(target_dir, '') NOT IN ('', '.') "
            "OR (json_valid(target_json) = 1 "
            "AND json_extract(target_json, '$.type') = 'local' "
            "AND COALESCE(json_extract(target_json, '$.project'), '') = '') "
            "THEN 1 ELSE 0 END AS direct_local "
            f"FROM sessions WHERE status != 'ended' AND {_ACTIVE_OR_UNSUPERSEDED_SQL} "
            "AND target_type = 'local' "
            "AND (target_dir IS NOT NULL OR (json_valid(config_json) = 1 "
            "AND json_extract(config_json, '$.placement_dir') IS NOT NULL))",
        ).fetchall():
            row_dirs = {
                d for d in (lexical_path_key(row["target_dir"]), lexical_path_key(row["pdir"]))
                if d is not None
            } | set(sess_overrides.get(row["id"], frozenset()))
            if (
                row["id"] not in exclude
                and (
                    row["wid"] is not None
                    or bool(row["ecwd"])
                    or row["pdir"] is not None
                    or bool(row["direct_local"])
                )
                and bool(row_dirs & eff_explicit_keys)
            ):
                matched_dir = next(iter(row_dirs & eff_explicit_keys))
                raise PlacementAdmissionError(
                    "placement_assigned",
                    f"Directory {explicit_dir or matched_dir} already has an assigned bridge "
                    f"({row['id']}); resume it or explicitly end it before creating another",
                    worktree_id=row["wid"] or worktree_id,
                    existing_session_id=row["id"],
                    existing_status=row["status"],
                )
        for key in eff_explicit_keys:
            dkey = dir_ownership_key(key)
            for row in conn.execute(
                "SELECT wo.session_id FROM worktree_ownership wo "
                "JOIN sessions s ON s.id = wo.session_id "
                f"WHERE wo.worktree_id = ? AND s.status != 'ended' AND {_JOIN_ACTIVE_OR_UNSUPERSEDED_SQL}",
                (dkey,),
            ).fetchall():
                if row["session_id"] not in exclude:
                    raise PlacementAdmissionError(
                        "placement_assigned",
                        f"Directory {explicit_dir or key} is currently owned by session "
                        f"{row['session_id']}; resume or explicitly end it first",
                        worktree_id=worktree_id,
                        existing_session_id=row["session_id"],
                    )
        for row in _live_session_rows(conn, where="cwd IS NOT NULL"):
            row_dict = dict(row)
            row_dirs = {
                d
                for d in (
                    lexical_path_key(row["cwd"]),
                    lexical_path_key(row["canonical_cwd"]),
                    lexical_path_key(overrides.get(row["session_id"])),
                )
                if d is not None
            }
            if (
                row["session_id"] not in exclude
                and bool(row_dirs & eff_explicit_keys)
                and _is_local_live_row(row_dict, local_host, foreign_machines=foreign_machines)
                and live_session_is_fresh(row_dict, ts, LIVE_SESSION_STALE_SECONDS)
            ):
                matched_dir = next(iter(row_dirs & eff_explicit_keys))
                raise PlacementAdmissionError(
                    "placement_assigned",
                    f"Directory {explicit_dir or matched_dir} has a live session ({row['session_id']}); "
                    "attach/resume or end it before creating another",
                    worktree_id=row["worktree_id"] or worktree_id,
                    existing_session_id=row["session_id"],
                )

    if eff_anchor_keys:
        anchor_key = worktree_id if worktree_id and repo_name_from_anchor_key(worktree_id) else None
        managed_anchor, live_anchor = _anchor_session_ids(
            conn,
            anchor_keys=eff_anchor_keys,
            anchor_key=anchor_key,
            exclude=exclude,
            now=ts,
            local_machine=local_host,
            foreign_machines=foreign_machines,
            skip_additional_coresidents=is_handoff_replacement,
            live_canonical_overrides=overrides,
            session_canonical_overrides=sess_overrides,
        )
        if managed_anchor:
            sid, status = managed_anchor[0]
            raise PlacementAdmissionError(
                "anchor_additional_requires_break_glass",
                f"Anchor already has an assigned bridge ({sid}); resume or explicitly end it, "
                "or pass --anchor --break-glass additional-anchor",
                worktree_id=anchor_key,
                existing_session_id=sid,
                existing_status=status,
                anchor_path=anchor_dir,
            )
        if live_anchor:
            sid = live_anchor[0]
            raise PlacementAdmissionError(
                "anchor_additional_requires_break_glass",
                f"Anchor already has a live session ({sid}); attach or end it, "
                "or pass --anchor --break-glass additional-anchor",
                worktree_id=anchor_key,
                existing_session_id=sid,
                anchor_path=anchor_dir,
            )


def check_placement_before_start(
    manager: SessionManager,
    target: SpawnTarget,
    *,
    exclude_session_ids: tuple[str, ...] = (),
    placement_anchor_dir: str | None = None,
    allow_additional_anchor: bool = False,
    agent_name: str | None = None,
    resolved_dir: str | None = None,
    head_cache: dict[str, Any] | None = None,
    defer_head_check: bool = False,
    session_snapshot: tuple[Any, ...] | None = None,
    revisions_out: dict[tuple[str, str], int] | None = None,
) -> dict[str, set[str]]:
    """Fail fast before local plugin preparation or spawn side effects."""
    if target.type != "local":
        return {}
    if not placement_anchor_dir and not allow_additional_anchor and not target.uses_worktree_owner:
        resolver = getattr(manager, "_resolver", None)
        if resolver is not None:
            matched_cfg, matched_repo = _find_anchor_agent(resolver, agent_name, target)
            if matched_cfg is not None:
                declared_support = getattr(matched_cfg, "supports_worktrees", None)
                if declared_support is None:
                    declared_support = resolve_repo_worktree_capability(matched_repo)
                if declared_support is True:
                    anchor_key = anchor_session_key(matched_repo) if matched_repo else target.worktree_id
                    raise PlacementAdmissionError(
                        "anchor_direct_requires_break_glass",
                        "Anchor-root creation defaults to managed worktree allocation; omit --target-dir/"
                        "--anchor to allocate a worktree, or pass explicit --anchor with --break-glass direct-anchor",
                        anchor_path=target.cwd,
                        worktree_id=anchor_key,
                    )
    worktree_id = target.worktree_id
    # Only treat target.cwd as an authoritative execution directory in preflight
    # when explicit_cwd is True, resolved_dir was resolved by prepare, or no
    # worktree owner will replace target.cwd.
    direct_cwd = bool(
        resolved_dir
        or target.explicit_cwd
        or (not target.uses_worktree_owner and not worktree_id)
    )
    candidate_dir = resolved_dir or target.cwd
    explicit_keys = (
        _dir_keys(candidate_dir)
        if direct_cwd and not placement_anchor_dir
        else frozenset()
    )
    explicit_dir = canonical_placement_dir(candidate_dir) if explicit_keys else None
    anchor_keys = _dir_keys(placement_anchor_dir) if placement_anchor_dir else frozenset()
    if not worktree_id and not explicit_keys and not anchor_keys:
        return {}
    exclude = {sid for sid in exclude_session_ids if sid}
    target_keys = explicit_keys | anchor_keys
    sess_overrides = prepare_managed_session_canonical_dirs(manager.db, target_keys=target_keys)
    if not allow_additional_anchor:
        sessions = session_snapshot if session_snapshot is not None else tuple(manager._sessions.values())
        for existing in sessions:
            ex_status = existing.status.value
            ex_active = ex_status in _ACTIVE_SESSION_STATUSES
            if (
                existing.session_id in exclude
                or ex_status == "ended"
                or existing.target.type != "local"
            ):
                continue
            matches_wt = bool(worktree_id and existing.target.worktree_id == worktree_id)
            existing_lex = lexical_path_key(existing.target.cwd)
            existing_dirs = set(sess_overrides.get(existing.session_id, frozenset()))
            if existing_lex is not None:
                existing_dirs.add(existing_lex)
            matches_dir = bool(
                explicit_keys
                and (
                    existing.target.worktree_id is not None
                    or existing.target.explicit_cwd
                    or not existing.target.uses_worktree_owner
                    or (
                        isinstance(existing.target.cwd, str)
                        and existing.target.cwd.strip() not in ("", ".")
                    )
                )
                and bool(existing_dirs & explicit_keys)
            )
            if not matches_wt and not matches_dir:
                continue
            # Consult persisted succession and reactivation: never skip an active
            # or explicitly reactivated predecessor whose historical successor_id is set.
            db_row = manager.db.get_session(existing.session_id)
            if anchor_keys and exclude and _config_flag(db_row, "allow_additional_anchor"):
                continue
            if (
                not ex_active
                and (
                    getattr(existing, "successor_id", None) is not None
                    or (db_row is not None and db_row.get("successor_id"))
                )
                and (db_row is None or db_row.get("status") not in _ACTIVE_SESSION_STATUSES)
                and not _is_reactivated_row(db_row)
            ):
                if db_row is not None and db_row.get("successor_id"):
                    existing.successor_id = db_row["successor_id"]
                continue
            if matches_wt:
                raise PlacementAdmissionError(
                    "placement_assigned",
                    f"Workspace {worktree_id} already has an assigned bridge "
                    f"({existing.session_id}); resume it or explicitly end it before creating another",
                    worktree_id=worktree_id,
                    existing_session_id=existing.session_id,
                    existing_status=existing.status.value,
                )
            if matches_dir:
                raise PlacementAdmissionError(
                    "placement_assigned",
                    f"Directory {explicit_dir or next(iter(existing_dirs & explicit_keys))} already has an assigned bridge "
                    f"({existing.session_id}); resume it or explicitly end it before creating another",
                    worktree_id=existing.target.worktree_id or worktree_id,
                    existing_session_id=existing.session_id,
                    existing_status=existing.status.value,
                )
    local_host = _manager_local_machine(manager)
    foreign_hosts = _manager_foreign_machines(manager)
    live_overrides = prepare_live_session_canonical_cwds(
        manager.db,
        local_machine=local_host,
        foreign_machines=foreign_hosts,
        target_keys=target_keys,
    )
    # Run cheap SQLite admission first so fresh live/wedged registrations and assigned
    # bridges fail immediately without spawning external Worktrees head queries.
    with manager.db._write_lock:
        conn = manager.db._get_conn()
        assert_placement_free_in_tx(
            conn,
            worktree_id=worktree_id,
            explicit_dir=explicit_dir,
            explicit_dir_keys=explicit_keys,
            anchor_dir=placement_anchor_dir,
            anchor_dir_keys=anchor_keys,
            allow_additional_anchor=allow_additional_anchor,
            is_handoff_replacement=bool(exclude),
            require_no_anchor_custody=bool(anchor_keys),
            exclude_session_ids=exclude_session_ids,
            retained_recovery_predicate=manager.db._retained_recovery_held_predicate(conn),
            local_machine=local_host,
            foreign_machines=foreign_hosts,
            live_canonical_overrides=live_overrides,
            session_canonical_overrides=sess_overrides,
        )
    if allow_additional_anchor:
        return {}
    from .placement_locality import find_stale_cli_worktree_candidates, verify_stale_cli_heads

    obs_revs: dict[tuple[str, str], int] = revisions_out if revisions_out is not None else {}
    stale_by_wt = find_stale_cli_worktree_candidates(
        manager.db, worktree_id=worktree_id, target_keys=target_keys, exclude=exclude,
        local_host=local_host, foreign_hosts=foreign_hosts, live_overrides=live_overrides,
        revisions_out=obs_revs,
    )
    if defer_head_check:
        return stale_by_wt
    verify_stale_cli_heads(stale_by_wt, head_cache=head_cache, db=manager.db, observed_revisions=obs_revs)
    return {}


def enforce_anchor_policy(
    req: StartSessionRequest,
    target: SpawnTarget,
    resolver: Any,
    mgr: SessionManager,
    *,
    agent_name: str | None = None,
    head_cache: dict[str, Any] | None = None,
    session_snapshot: tuple[Any, ...] | None = None,
) -> tuple[bool, str | None]:
    """Enforce default worktree allocation and explicit scoped break-glass for anchor roots.

    Returns ``(allow_additional_anchor, placement_anchor_dir)``.
    """
    from .worktree_head import resolve_head

    anchor_direct = bool(getattr(req, "anchor_direct", False))
    break_glass = getattr(req, "anchor_break_glass", None)
    resolved_agent = agent_name if agent_name is not None else req.agent
    if target.type != "local":
        if anchor_direct:
            raise PlacementAdmissionError(
                "anchor_eligibility_refused",
                "Direct anchor creation requires a local repository target",
            )
        return False, None

    target_norm = norm_path(target.cwd)
    anchor_key_repo = repo_name_from_anchor_key(target.worktree_id or "")
    if anchor_key_repo is not None:
        key_cfg, _key_repo = _find_anchor_by_repo(resolver, anchor_key_repo)
        if key_cfg is not None:
            key_cwd = norm_path(getattr(key_cfg, "cwd", None))
            if key_cwd and target_norm and key_cwd != target_norm:
                raise PlacementAdmissionError(
                    "anchor_eligibility_refused",
                    "Anchor worktree key does not match the target execution directory",
                    worktree_id=target.worktree_id,
                    anchor_path=target.cwd,
                )
        elif anchor_direct:
            raise PlacementAdmissionError(
                "anchor_eligibility_refused",
                "Anchor worktree key does not match a registered local repository",
                worktree_id=target.worktree_id,
                anchor_path=target.cwd,
            )

    if anchor_direct:
        if target.worktree_id and anchor_key_repo is None:
            raise PlacementAdmissionError(
                "anchor_eligibility_refused",
                "Direct anchor break-glass cannot target a non-anchor worktree ID",
                worktree_id=target.worktree_id,
            )
        if not target.cwd or not Path(target.cwd).is_dir():
            raise PlacementAdmissionError(
                "anchor_eligibility_refused",
                "Direct anchor creation requires an existing local repository directory",
                anchor_path=target.cwd,
            )
        if resolved_agent and resolver is not None:
            cfg = getattr(resolver, "agents", {}).get(resolved_agent)
            cfg_cwd = norm_path(getattr(cfg, "cwd", None)) if cfg is not None else None
            if cfg_cwd and req.target_dir and norm_path(req.target_dir) != cfg_cwd:
                raise PlacementAdmissionError(
                    "anchor_eligibility_refused",
                    "Requested --target-dir does not match the selected repository's anchor root",
                    anchor_path=req.target_dir,
                )

    matched_cfg, matched_repo = _find_anchor_agent(resolver, resolved_agent, target)
    if anchor_direct and matched_cfg is None:
        raise PlacementAdmissionError(
            "anchor_eligibility_refused",
            "Direct anchor break-glass requires a registered local repository anchor",
            anchor_path=target.cwd,
        )
    declared_support = getattr(matched_cfg, "supports_worktrees", None)
    if declared_support is None and matched_cfg is not None:
        declared_support = resolve_repo_worktree_capability(matched_repo)
    supports_worktrees = declared_support is True
    explicit_anchor_key = repo_name_from_anchor_key(target.worktree_id or "") is not None
    is_worktree_capable_anchor = bool(
        supports_worktrees and (anchor_direct or explicit_anchor_key or not target.uses_worktree_owner)
    )

    if is_worktree_capable_anchor and not anchor_direct:
        anchor_key = anchor_session_key(matched_repo) if matched_repo else target.worktree_id
        raise PlacementAdmissionError(
            "anchor_direct_requires_break_glass",
            "Anchor-root creation defaults to managed worktree allocation; omit --target-dir/"
            "--anchor to allocate a worktree, or pass explicit --anchor with --break-glass direct-anchor",
            anchor_path=target.cwd,
            worktree_id=anchor_key,
        )

    if not anchor_direct:
        return False, None

    target.explicit_cwd = True
    anchor_dir = norm_path(target.cwd)
    anchor_key = target.worktree_id or (anchor_session_key(matched_repo) if matched_repo else None)
    if anchor_key:
        cache = head_cache if head_cache is not None else {}
        head = cache.get(anchor_key)
        if head is None:
            head = resolve_head(anchor_key)
            cache[anchor_key] = head
        if head.pending_handoff:
            raise PlacementAdmissionError(
                "worktree_head_pending",
                f"Anchor {anchor_key} has a pending handoff; resolve it before creating another session",
                worktree_id=anchor_key,
            )

    allow_additional = break_glass == "additional-anchor"
    check_placement_before_start(
        mgr, target, placement_anchor_dir=anchor_dir,
        allow_additional_anchor=allow_additional,
        head_cache=head_cache, session_snapshot=session_snapshot,
    )
    return allow_additional, anchor_dir
