"""Refresh exact-session guidance files after pair recovery or session resume."""

from __future__ import annotations

import importlib.metadata
import json
import re
import time
from pathlib import Path
from types import ModuleType
from typing import Any

from . import config as cfg
from . import related_briefing, session_context, tracking


def _package_version() -> str:
    try:
        return importlib.metadata.version("agent-worktrees")
    except importlib.metadata.PackageNotFoundError:
        return "0"

_SESSION_IDENTIFIER = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,127})$")
_GUIDANCE_MAX_BYTES = 16 * 1024


def _valid_session_id(session_id: object) -> str | None:
    if not isinstance(session_id, str):
        return None
    cleaned = session_id.strip()
    if not cleaned or _SESSION_IDENTIFIER.fullmatch(cleaned) is None:
        return None
    return cleaned


def _existing_session_dir(
    home: Path, session_id: str, hook_runtime: ModuleType,
) -> Path | None:
    """Return an existing, contained, non-reparse session-state directory."""
    copilot_root_fn = getattr(hook_runtime, "_copilot_root_for", None)
    is_link_fn = getattr(hook_runtime, "is_link_or_reparse", None)
    if not callable(copilot_root_fn) or not callable(is_link_fn):
        return None
    copilot_root = copilot_root_fn(home)
    if (
        not isinstance(copilot_root, Path)
        or not copilot_root.is_dir()
        or is_link_fn(copilot_root)
    ):
        return None
    state_root_dir = copilot_root / "session-state"
    if not state_root_dir.is_dir() or is_link_fn(state_root_dir):
        return None
    resolved_state = state_root_dir.resolve()
    session_dir = resolved_state / session_id
    if not session_dir.is_dir() or is_link_fn(session_dir):
        return None
    try:
        resolved_session = session_dir.resolve()
        resolved_session.relative_to(resolved_state)
    except (OSError, ValueError):
        return None
    return resolved_session


def _next_refresh_timestamp(target: Path, hook_runtime: ModuleType) -> int:
    """Return a millisecond epoch timestamp strictly newer than any existing marker."""
    now_ms = int(time.time() * 1000)
    read_fn = getattr(hook_runtime, "read_bounded_text", None)
    owner_fn = getattr(hook_runtime, "_guidance_owner", None)
    if not callable(read_fn) or not callable(owner_fn):
        return now_ms
    existing = read_fn(target, limit=_GUIDANCE_MAX_BYTES)
    owner = owner_fn(existing) if isinstance(existing, str) else None
    if isinstance(owner, dict):
        raw_ts = owner.get("timestamp")
        if isinstance(raw_ts, (int, float)):
            return max(now_ms, int(raw_ts) + 1)
    return now_ms


def worktree_session_ids(record: tracking.WorktreeRecord) -> list[str]:
    """Return deduplicated active/head session IDs eligible for guidance refresh."""
    candidates: list[str] = []
    seen: set[str] = set()

    def _add(raw: object) -> None:
        sid = _valid_session_id(raw)
        if sid is not None and sid not in seen:
            seen.add(sid)
            candidates.append(sid)

    _add(record.resolved_head_session)
    for entry in record.sessions or ():
        if entry.state == "active":
            _add(entry.session_id)
    if not candidates and record.head_session:
        _add(record.head_session)
    return candidates


def _write_snapshot_file(
    runtime_root: Path, name: str, launch_key: str, output_text: str,
) -> None:
    if not launch_key:
        return
    root = runtime_root / ".session-context"
    target = root / f"{name}-{launch_key}.json"
    temporary = target.with_name(f"{target.name}.{time.time_ns()}.tmp")
    try:
        root.mkdir(parents=True, exist_ok=True)
        temporary.write_text(
            json.dumps(
                {"launchKey": launch_key, "output": output_text},
                separators=(",", ":"),
            ),
            encoding="utf-8",
        )
        temporary.replace(target)
    except OSError:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def refresh_session_guidance(
    config: cfg.Config,
    record: tracking.WorktreeRecord,
    session_id: str,
    *,
    source: str = "refresh",
    home: Path | None = None,
    pane_id: str | None = None,
    mux_session: str | None = None,
) -> bool:
    """Recompute and rewrite exact-session guidance for an existing local session.

    Best-effort and fail-open: never creates stray session-state folders and
    never raises into callers such as ``knowledge repair-pair`` or
    ``register-session``.
    """
    valid_id = _valid_session_id(session_id)
    if valid_id is None:
        return False
    target_cwd = str(getattr(record, "worktree_path", "") or "").strip()
    if not target_cwd:
        return False
    resolved_home = home or Path.home()
    try:
        from . import __main__ as core

        hook_client = core._load_hook_client_module()
        if hook_client is None:
            return False
        hook_runtime = getattr(hook_client, "_RUNTIME", None)
        if hook_runtime is None:
            return False
        if _existing_session_dir(resolved_home, valid_id, hook_runtime) is None:
            return False
        target = hook_runtime.guidance_target(resolved_home, valid_id)
        if target is None:
            return False
        refresh_ts = _next_refresh_timestamp(target, hook_runtime)

        registry_context = session_context.render_registry_context(
            config,
            record,
            cwd=target_cwd,
            pane_id=pane_id,
            mux_session=mux_session,
        )
        message = f"[agent-worktrees] This Copilot session is bound.\n{registry_context}"
        message = related_briefing.augment_session_message(
            message, config, record, cwd=target_cwd, session_id=valid_id,
        )
        machine_text = session_context.render_machine_context(config)

        payload: dict[str, Any] = {
            "sessionId": valid_id,
            "cwd": target_cwd,
            "source": source,
            "timestamp": refresh_ts,
        }
        enriched = hook_client._enrich_session_payload(payload)
        meta = enriched.get("_agentWorktrees")
        if isinstance(meta, dict) and not meta.get("pluginVersion"):
            meta["pluginVersion"] = _package_version()
        reg_json = json.dumps({"additionalContext": message})
        mach_json = json.dumps({"additionalContext": machine_text})
        core._write_session_lifecycle_snapshot("register-session", enriched, reg_json)
        core._write_session_lifecycle_snapshot("machine-context", enriched, mach_json)
        selected_root_fn = getattr(hook_client, "_selected_runtime_root", None)
        selected_root = (
            selected_root_fn(resolved_home) if callable(selected_root_fn) else None
        )
        if isinstance(selected_root, Path):
            launch_key = hook_runtime.session_launch_key(enriched)
            _write_snapshot_file(selected_root, "register-session", launch_key, reg_json)
            _write_snapshot_file(selected_root, "machine-context", launch_key, mach_json)
        return bool(
            hook_client._write_session_guidance(
                enriched,
                home=resolved_home,
                decision_context=message,
                claim_launch=True,
            )
        )
    except Exception:
        return False


def refresh_after_register(
    record_or_path: tracking.WorktreeRecord | Path | None,
    session_id: str | None,
    *,
    source: str = "register-session",
    pane_id: str | None = None,
    mux_session: str | None = None,
) -> bool:
    """Best-effort guidance refresh invoked from direct ``register-session``."""
    if record_or_path is None or not session_id:
        return False
    try:
        record = (
            tracking.load_record(record_or_path)
            if isinstance(record_or_path, Path)
            else record_or_path
        )
        config = cfg.load_config(include_control_plane_related_pr=False)
        return refresh_session_guidance(
            config,
            record,
            session_id,
            source=source,
            pane_id=pane_id,
            mux_session=mux_session,
        )
    except Exception:
        return False


def refresh_worktree_session_guidance(
    config: cfg.Config,
    record: tracking.WorktreeRecord,
    *,
    source: str = "repair-pair",
    home: Path | None = None,
) -> list[str]:
    """Refresh guidance for every active/head session of ``record`` on disk."""
    refreshed: list[str] = []
    for session_id in worktree_session_ids(record):
        if refresh_session_guidance(
            config, record, session_id, source=source, home=home,
        ):
            refreshed.append(session_id)
    return refreshed
