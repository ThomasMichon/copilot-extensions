"""WezTerm + Worktree Manager terminal bridge over local ``status-monitor`` feeds.

Reads local ``worktrees-read`` and mirrored ``fleet-mirror-read`` state from
the resident ``status-monitor`` loopback endpoint (<10 ms warm read, zero SSH),
formats compact tab titles, builds direct ``psmux``/``tmux``/``ssh -t`` attach
and safe parked recovery-resume commands, and plans/applies tab reconciliation
through ``terminal-control-v1``.
"""

from __future__ import annotations

import json
import os
import re
import select
import socket
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from machine_transport import resolve_machine_selection, resolve_ssh_target

from . import agent_plugin_runtime, harness_state, machine_roster
from .terminal_bridge_attach import (
    _SAFE_MUX_SESSION_RE as _SAFE_MUX_SESSION_RE,
    _SAFE_PROJECT_RE as _SAFE_PROJECT_RE,
    _SAFE_WORKTREE_ID_RE as _SAFE_WORKTREE_ID_RE,
    build_direct_attach_argv as build_direct_attach_argv,
    build_parked_resume_argv as build_parked_resume_argv,
    validate_safe_token as _validate_safe_token,
    wrap_remote_attach_argv as wrap_remote_attach_argv,
)
from .terminal_bridge_titles import (
    GLYPH_ATTN as GLYPH_ATTN,
    GLYPH_CLEAN as GLYPH_CLEAN,
    GLYPH_DIRTY as GLYPH_DIRTY,
    GLYPH_PARKED as GLYPH_PARKED,
    GLYPH_PULSE as GLYPH_PULSE,
    _ACTIVE_STATES as _ACTIVE_STATES,
    _ATTENTION_STATES as _ATTENTION_STATES,
    _BADGE_PREFIX_RE as _BADGE_PREFIX_RE,
    _INLINE_BADGE_RE as _INLINE_BADGE_RE,
    _MAX_TAB_TITLE_LEN as _MAX_TAB_TITLE_LEN,
    _TERMINAL_STATES as _TERMINAL_STATES,
    _TIMESTAMPED_WT_ID_RE as _TIMESTAMPED_WT_ID_RE,
    derive_codename_and_id4 as derive_codename_and_id4,
    disposition_glyph as disposition_glyph,
    extract_machine_badge as extract_machine_badge,
    format_machine_tag as format_machine_tag,
    format_stable_tab_title as format_stable_tab_title,
    format_tab_title as format_tab_title,
)
from .worktree_reporting_contract import parse_reporting_context

_MAX_FRAME_BYTES = 256 * 1024
_MAX_SNAPSHOT_BYTES = 16 * 1024 * 1024
_SNAPSHOT_ACTIONS = frozenset({"worktrees-read", "fleet-mirror-read"})
_DEFAULT_TIMEOUT_S = 2.0
_PULSE_FRESH_SECS = 90.0


def _request_bytes(token: str, action: str, payload: dict[str, Any]) -> bytes:
    return json.dumps({"version": 1, "token": token, "action": action, "payload": payload}, separators=(",", ":"), ensure_ascii=False).encode("utf-8") + b"\n"


def _read_line(
    sock: socket.socket,
    *,
    deadline: float,
    max_bytes: int = _MAX_FRAME_BYTES,
) -> bytes | None:
    pending = bytearray()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("resident control response timed out")
        readable, _, _ = select.select([sock], [], [], min(remaining, 0.1))
        if not readable:
            continue
        chunk = sock.recv(65536)
        if not chunk:
            return bytes(pending) if pending else None
        pending.extend(chunk)
        if len(pending) > max_bytes:
            raise ValueError("resident control response exceeded frame bound")
        if b"\n" in pending:
            return bytes(pending.partition(b"\n")[0])


def _default_runtime_home() -> Path | None:
    override = os.environ.get("AGENT_WORKTREES_HOME", "").strip()
    if override:
        return Path(override).expanduser()
    slot = agent_plugin_runtime.resolve_installed_plugin_slot(
        "agent-worktrees", allow_shared_application=True,
    )
    if slot is None:
        return None
    return slot.parent.parent


def _resident_call(
    action: str,
    payload: dict[str, Any],
    *,
    runtime_home: Path | None = None,
    timeout: float = _DEFAULT_TIMEOUT_S,
    max_bytes: int | None = None,
) -> dict[str, Any] | None:
    """Send one authenticated point request to the local loopback ``status-monitor``."""
    from zdd import routing

    root = runtime_home if runtime_home is not None else _default_runtime_home()
    if root is None:
        return None
    limit = (
        max_bytes
        if max_bytes is not None
        else (_MAX_SNAPSHOT_BYTES if action in _SNAPSHOT_ACTIONS else _MAX_FRAME_BYTES)
    )
    deadline = time.monotonic() + max(0.2, float(timeout))
    try:
        endpoint = routing.read_active_endpoint(root / "status-monitor-routing")
        if endpoint is None or endpoint.client_host not in {"127.0.0.1", "::1"}:
            return None
        token_path = root / "status-monitor-control.token"
        if not token_path.is_file():
            return None
        token = token_path.read_text(encoding="utf-8").strip()
        if not token:
            return None
        with socket.create_connection(
            (endpoint.client_host, endpoint.port),
            timeout=min(timeout, 0.5),
        ) as sock:
            sock.sendall(_request_bytes(token, action, payload))
            raw = _read_line(sock, deadline=deadline, max_bytes=limit)
        if not raw:
            return None
        decoded = json.loads(raw.decode("utf-8"))
        result = decoded.get("result") if isinstance(decoded, dict) else None
        return result if isinstance(result, dict) else None
    except Exception:
        return None


def call_resident_terminal_control(
    payload: dict[str, Any],
    *,
    runtime_home: Path | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Invoke ``terminal-control-v1`` on the local resident ``status-monitor``."""
    def _err(code: str, msg: str) -> dict[str, Any]:
        return {"ok": False, "contract_version": 1, "error": {"code": code, "message": msg}}

    health = _resident_call("health", {}, runtime_home=runtime_home, timeout=min(timeout, 1.0))
    if health is None:
        return _err("monitor-unavailable", "resident status-monitor is unavailable")
    caps = health.get("capabilities")
    if not isinstance(caps, list) or "terminal-control-v1" not in caps:
        return _err("capability-unavailable", "resident status-monitor does not advertise terminal-control-v1")
    result = _resident_call(
        "terminal-control", {"contract_version": 1, **payload},
        runtime_home=runtime_home, timeout=timeout,
    )
    if result is None:
        return _err("monitor-unavailable", "resident status-monitor terminal-control request failed")
    return result


@dataclass(frozen=True)
class TerminalWorktreeEntry:
    """Unified local + mirrored remote worktree descriptor for terminal bridges."""

    origin_env_id: str
    project: str
    worktree_id: str
    id4: str
    codename: str
    title: str
    machine: str
    env: str
    is_local: bool
    status: str
    state: str
    dirty: bool
    live_pulse: bool
    mux_session: str | None
    mux_live: bool
    recovery_candidate: bool
    startup_policy: str
    path: str
    ssh_alias: str | None
    ssh_shell: str | None
    tab_title: str
    attach_argv: tuple[str, ...]
    parked_resume_argv: tuple[str, ...] | None
    interface: str = "cli"
    started_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["attach_argv"] = list(self.attach_argv)
        data["parked_resume_argv"] = (
            list(self.parked_resume_argv) if self.parked_resume_argv is not None else None
        )
        return data


def is_cli_agent_entry(entry: Mapping[str, Any]) -> bool:
    """Return True when *entry* is a CLI agent (excluding ACP-driven sessions)."""
    return str(entry.get("interface") or "cli").strip().lower() != "acp"


def agent_sort_key(entry: Mapping[str, Any]) -> tuple[int, str, str, int, str, str]:
    """Sort key grouping agents by ``(local-first, machine, env)``, then oldest ``started_at`` first."""
    is_local = bool(entry.get("is_local", True))
    machine = str(entry.get("machine") or "").strip().lower()
    env = _normalize_env_label(str(entry.get("env") or ""))
    started = str(entry.get("started_at") or "").strip()
    wt_id = str(entry.get("worktree_id") or "").strip()
    return (0 if is_local else 1, machine, env, 0 if started else 1, started, wt_id)


def _normalize_env_label(env: str) -> str:
    norm = (env or "").strip().lower()
    if norm in {"win", "windows", "win32"}:
        return "windows"
    if norm == "wsl":
        return "wsl"
    if norm == "linux":
        return "linux"
    return norm or ("windows" if os.name == "nt" else "linux")


def _parse_pulse_timestamp(raw: object) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (ValueError, TypeError, OverflowError):
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _derive_live_pulse(row: Mapping[str, Any], *, now_utc: datetime | None = None) -> bool:
    """Derive active-work pulse from ``live_rest`` with ``live_intent_at``/``idle`` fallback."""
    rest = str(row.get("live_rest") or "").strip().lower()
    if rest == "busy":
        return True
    if rest in {"idle", "awaiting-operator"}:
        return False
    if row.get("live_pulse") is True or row.get("agent_active") is True:
        return True
    if row.get("live_intent_idle"):
        return False
    dt = _parse_pulse_timestamp(row.get("live_intent_at"))
    if dt is None:
        return False
    now = now_utc if now_utc is not None else datetime.now(timezone.utc)
    age = max(0.0, (now - dt).total_seconds())
    return age <= _PULSE_FRESH_SECS


def _entry_from_row(
    row: Mapping[str, Any],
    *,
    project: str,
    is_local: bool,
    origin_env_id: str = "",
    reporting_context: Mapping[str, Any] | None = None,
    fallback_machine: str = "",
    fallback_env: str = "",
    ssh_alias: str | None = None,
    ssh_shell: str | None = None,
    transport_argv: Sequence[str] | None = None,
    wrap_remote_script: Path | None = None,
    manager_command: Sequence[str] | None = None,
    now_utc: datetime | None = None,
) -> TerminalWorktreeEntry | None:
    wt_id = str(row.get("id") or row.get("worktree_id") or "").strip()
    if not wt_id or not _SAFE_WORKTREE_ID_RE.fullmatch(wt_id):
        return None
    codename, id4 = derive_codename_and_id4(wt_id, str(row.get("codename") or ""))
    title = str(row.get("title") or "").strip()

    if reporting_context is not None:
        if reporting_context.get("status") == "resolved":
            machine = str(reporting_context.get("machine") or "").strip()
            env = str(reporting_context.get("environment") or "").strip()
        else:
            # Explicitly unavailable reporter must not revive stale row naming.
            machine = ""
            env = str(fallback_env or "").strip()
    else:
        machine = str(row.get("machine") or fallback_machine or "").strip()
        env = str(row.get("environment") or row.get("env") or row.get("platform") or fallback_env or "").strip()

    norm_env = _normalize_env_label(env)
    resolved_origin = (
        origin_env_id.strip().lower()
        if origin_env_id.strip()
        else f"{(machine or 'local').lower()}:{norm_env}"
    )

    lifecycle_status = str(row.get("status") or "").strip().lower()
    disposition_state = str(row.get("state") or "").strip().lower()
    dirty = bool(row.get("dirty") or row.get("has_uncommitted_changes"))
    if not dirty and disposition_state in {"dirty", "uncommitted", "modified"}:
        dirty = True

    # Real worktrees_projection rows emit mux_session as a bool (True -> live wt-<id> session).
    raw_mux_session = row.get("mux_session")
    canonical_mux_name = f"wt-{wt_id.replace('.', '_')}"
    if isinstance(raw_mux_session, bool):
        mux_live = raw_mux_session
        mux_session_raw = canonical_mux_name if raw_mux_session else ""
    else:
        mux_session_raw = str(raw_mux_session or row.get("tmux_session") or "").strip()
        mux_live = bool(row.get("mux_live") or row.get("tmux_live") or row.get("has_live_mux"))
        if not mux_session_raw and mux_live:
            mux_session_raw = canonical_mux_name
    mux_session = mux_session_raw if mux_session_raw and _SAFE_MUX_SESSION_RE.fullmatch(mux_session_raw) else None

    live_pulse = _derive_live_pulse(row, now_utc=now_utc)
    recovery_candidate = bool(row.get("recovery_candidate", False))
    startup_policy = str(row.get("startup_policy") or "manual").strip().lower()
    if startup_policy not in {"manual", "reopen-tab", "auto-embody"}:
        startup_policy = "manual"
    path = str(row.get("path") or "").strip()

    is_terminal = lifecycle_status in _TERMINAL_STATES or disposition_state in _TERMINAL_STATES
    tab_title = format_tab_title(
        machine=machine,
        env=env,
        worktree_id=wt_id,
        codename=codename,
        state=disposition_state,
        dirty=dirty,
        live_pulse=live_pulse,
        recovery_candidate=recovery_candidate,
        mux_live=mux_live,
        is_final=is_terminal,
    )
    row_transport = transport_argv
    if row_transport is None:
        raw_t = row.get("transport_argv")
        if isinstance(raw_t, (list, tuple)) and all(isinstance(item, str) for item in raw_t):
            row_transport = list(raw_t)
    wrap_script = None if is_local else wrap_remote_script
    attach_argv = tuple(
        build_direct_attach_argv(
            project=project,
            worktree_id=wt_id,
            is_local=is_local,
            env=env,
            mux_session=mux_session,
            mux_live=mux_live,
            ssh_alias=ssh_alias,
            ssh_shell=ssh_shell,
            transport_argv=row_transport,
            wrap_remote_script=wrap_script,
            origin_env_id=resolved_origin,
            machine=machine,
            tab_title=tab_title,
        )
    )
    needs_parked = (
        not mux_live
        and (recovery_candidate or startup_policy == "reopen-tab")
        and not is_terminal
        and (is_local or bool(attach_argv))
    )
    parked_argv = (
        tuple(
            build_parked_resume_argv(
                project=project,
                worktree_id=wt_id,
                machine=machine,
                title=title or codename,
                origin_env_id=resolved_origin,
                remote_env="" if is_local else norm_env,
                ssh_alias=None if is_local else ssh_alias,
                ssh_shell=None if is_local else ssh_shell,
                transport_argv=None if is_local else row_transport,
                manager_command=manager_command,
            )
        )
        if needs_parked
        else None
    )
    raw_iface = str(row.get("interface") or "").strip().lower()
    interface = raw_iface if raw_iface in {"cli", "acp"} else "cli"
    started_at = str(row.get("started_at") or row.get("created_at") or "").strip()
    return TerminalWorktreeEntry(
        origin_env_id=resolved_origin,
        project=project,
        worktree_id=wt_id,
        id4=id4,
        codename=codename,
        title=title,
        machine=machine,
        env=env,
        is_local=is_local,
        status=lifecycle_status,
        state=disposition_state,
        dirty=dirty,
        live_pulse=live_pulse,
        mux_session=mux_session,
        mux_live=mux_live,
        recovery_candidate=recovery_candidate,
        startup_policy=startup_policy,
        path=path,
        ssh_alias=ssh_alias,
        ssh_shell=ssh_shell,
        tab_title=tab_title,
        attach_argv=attach_argv,
        parked_resume_argv=parked_argv,
        interface=interface,
        started_at=started_at,
    )


def _resolve_peer_ssh(
    roster_entries: Any,
    machine: str,
    env: str,
) -> tuple[str | None, str | None]:
    if not roster_entries or not machine:
        return None, None
    try:
        selected = resolve_machine_selection(
            roster_entries, machine, env or None, allow_physical_context=True,
        )
        if selected.entry is None:
            return None, None
        alias, shell = resolve_ssh_target(selected.entry)
        # Reject incomplete pairs: resolve_ssh_target returns (entry.key, "") when no SSH env exists.
        if not alias or not shell:
            return None, None
        return alias, shell
    except Exception:
        return None, None


def _load_project_machine_roster(project: str, *, runtime_home: Path | None = None) -> Any:
    """Load the project's machine roster, resolving scoped installs without Picker process state."""
    try:
        return machine_roster.selected_entries(project)
    except Exception:
        if not os.environ.get("COPILOT_EXTENSIONS_CONTEXT"):
            return None
    try:
        home = harness_state.home()
        registry = (
            runtime_home
            if runtime_home is not None
            else agent_plugin_runtime._namespaced_plugin_root("agent-worktrees")
        )
        if registry is None:
            return None
        documents: dict[Path, dict[str, Any] | None] = {}

        def read(path: Path) -> dict[str, Any] | None:
            if path not in documents:
                try:
                    path.lstat()
                except FileNotFoundError:
                    if harness_state._has_dangling_link(path):
                        raise ValueError("Configured source contains a dangling link")
                    documents[path] = None
                else:
                    documents[path] = harness_state._read_yaml(path, strict=True)
            return documents[path]

        def read_registry(path: Path) -> dict[str, Any]:
            return read(path) or {}

        inputs = harness_state.ProfileInputRoots(registry, {})
        selection = harness_state.project_anchor_selection(
            project, home, reader=read_registry, input_roots=inputs,
        )
        anchor = selection.anchor
        if not anchor or not Path(anchor).is_absolute() or not Path(anchor).is_dir():
            return None

        projects_doc = read_registry(registry / "projects.yaml")
        raw_proj = (projects_doc.get("projects") or {}).get(project) if isinstance(projects_doc.get("projects"), dict) else None
        raw_cfg_dir = raw_proj.get("config_dir") if isinstance(raw_proj, dict) else None
        project_dir = Path(str(raw_cfg_dir)).expanduser() if raw_cfg_dir else (home / f".{project}")

        def supplier() -> Path:
            config = read(project_dir / "config.yaml") or {}
            knowledge = config.get("knowledge_repo")
            if not isinstance(knowledge, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", knowledge):
                raise ValueError("Source project has no configured machine registry")
            overlay = harness_state.project_anchor_selection(
                knowledge, home, reader=read_registry, require_project=False, input_roots=inputs,
            )
            if not overlay.anchor or not Path(overlay.anchor).is_absolute() or not Path(overlay.anchor).is_dir():
                raise ValueError("Configured machine supplier is unavailable")
            root = Path(overlay.anchor)
            for path in (root / ".agent-worktrees" / "machines.yaml", root / "machines.yaml"):
                if read(path) is not None:
                    return path
            raise FileNotFoundError("Configured machine supplier has no registry")

        return machine_roster.read_entries(Path(anchor), read=read, supplier=supplier)
    except Exception:
        return None


def read_warm_snapshot(
    project: str,
    *,
    runtime_home: Path | None = None,
    timeout: float = _DEFAULT_TIMEOUT_S,
    resident_caller: Callable[..., dict[str, Any] | None] | None = None,
    manager_command: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Read unified local + mirrored remote worktrees from resident ``status-monitor``."""
    safe_project = _validate_safe_token(project, _SAFE_PROJECT_RE, "project")
    caller = resident_caller if resident_caller is not None else _resident_call
    resolved_home = _default_runtime_home() if (runtime_home is None and resident_caller is None) else runtime_home
    if runtime_home is None and resident_caller is None and resolved_home is None:
        return {
            "ok": False, "contract_version": 1, "project": safe_project,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "local_available": False, "mirror_available": False, "peers": [], "entries": [],
        }
    local_resp = caller(
        "worktrees-read", {"contract_version": 1, "project": safe_project},
        runtime_home=resolved_home, timeout=timeout,
    )
    local_available = bool(isinstance(local_resp, dict) and local_resp.get("ok") is True)
    entries: list[TerminalWorktreeEntry] = []
    seen_keys: set[tuple[str, str, str]] = set()

    if local_available and isinstance(local_resp, dict):
        try:
            local_reporter = parse_reporting_context(local_resp)
        except ValueError:
            local_reporter = None
        raw_rows = local_resp.get("worktrees")
        if isinstance(raw_rows, list):
            for raw in raw_rows:
                if not isinstance(raw, Mapping):
                    continue
                entry = _entry_from_row(
                    raw, project=safe_project, is_local=True,
                    reporting_context=local_reporter, manager_command=manager_command,
                )
                if entry is not None:
                    seen_keys.add((entry.origin_env_id, entry.project, entry.worktree_id))
                    entries.append(entry)

    mirror_resp = caller(
        "fleet-mirror-read", {"contract_version": 1, "project": safe_project},
        runtime_home=resolved_home, timeout=timeout,
    )
    mirror_available = bool(isinstance(mirror_resp, dict) and mirror_resp.get("ok") is True)
    peers: list[dict[str, Any]] = []
    peer_reporters: dict[str, dict[str, Any] | None] = {}

    if mirror_available and isinstance(mirror_resp, dict):
        raw_peers = mirror_resp.get("peers")
        if isinstance(raw_peers, list):
            for peer_obj in raw_peers:
                if isinstance(peer_obj, dict):
                    peers.append(peer_obj)
                    origin_key = str(peer_obj.get("origin_env_id") or "").strip().lower()
                    if origin_key:
                        try:
                            peer_reporters[origin_key] = parse_reporting_context(peer_obj)
                        except ValueError:
                            peer_reporters[origin_key] = None
        from . import relocated_launch

        wrap_script = relocated_launch._relocated_launch_script()
        roster_entries = _load_project_machine_roster(safe_project, runtime_home=resolved_home)
        raw_mirror_rows = mirror_resp.get("worktrees")
        if isinstance(raw_mirror_rows, list):
            for wrapper in raw_mirror_rows:
                if not isinstance(wrapper, Mapping):
                    continue
                raw_wt = wrapper.get("wt")
                wt_row: Mapping[str, Any] = raw_wt if isinstance(raw_wt, Mapping) else wrapper
                origin = str(wrapper.get("origin_env_id") or "").strip().lower()
                origin_machine, _, origin_env = origin.partition(":")
                peer_reporter = peer_reporters.get(origin)
                alias, shell = _resolve_peer_ssh(roster_entries, origin_machine, origin_env)
                raw_transport = wt_row.get("transport_argv") or wrapper.get("transport_argv")
                transport = (
                    list(raw_transport)
                    if isinstance(raw_transport, (list, tuple)) and all(isinstance(x, str) for x in raw_transport)
                    else None
                )
                entry = _entry_from_row(
                    wt_row,
                    project=safe_project,
                    is_local=False,
                    origin_env_id=origin,
                    reporting_context=peer_reporter,
                    fallback_machine=origin_machine,
                    fallback_env=origin_env,
                    ssh_alias=alias,
                    ssh_shell=shell,
                    transport_argv=transport,
                    wrap_remote_script=wrap_script,
                    manager_command=manager_command,
                )
                if entry is None:
                    continue
                key = (entry.origin_env_id, entry.project, entry.worktree_id)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                entries.append(entry)

    entries.sort(
        key=lambda e: (
            0 if e.is_local else 1,
            e.machine.lower(),
            _normalize_env_label(e.env),
            0 if e.started_at else 1,
            e.started_at,
            0 if e.mux_live else (1 if e.recovery_candidate else 2),
            e.worktree_id,
        )
    )
    return {
        "ok": local_available or mirror_available,
        "contract_version": 1,
        "project": safe_project,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "local_available": local_available,
        "mirror_available": mirror_available,
        "peers": peers,
        "entries": [e.to_dict() for e in entries],
    }


@dataclass(frozen=True)
class TabReconcilePlan:
    """Deterministic diff between warm worktree state and live terminal panes."""

    open_background_mux: tuple[dict[str, Any], ...]
    open_parked_recovery: tuple[dict[str, Any], ...]
    update_titles: tuple[dict[str, Any], ...]
    stale_final_tabs: tuple[dict[str, Any], ...] = ()
    close_duplicate_tabs: tuple[dict[str, Any], ...] = ()
    duplicate_wt_ids: frozenset[str] = frozenset()
    duplicate_tags_for_wt: tuple[tuple[str, tuple[str, ...]], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "open_background_mux": list(self.open_background_mux),
            "open_parked_recovery": list(self.open_parked_recovery),
            "update_titles": list(self.update_titles),
            "stale_final_tabs": list(self.stale_final_tabs),
        }
        if self.close_duplicate_tabs:
            data["close_duplicate_tabs"] = list(self.close_duplicate_tabs)
        return data


def pane_matches_entry(
    pane: Mapping[str, Any],
    entry: Mapping[str, Any],
    *,
    duplicate_wt_ids: set[str] | frozenset[str] = frozenset(),
    duplicate_tags_for_wt: Mapping[str, set[str]] | None = None,
    explicit_origin: bool = False,
) -> bool:
    """Match a terminal pane to a worktree entry using origin-aware disambiguation."""
    wt_id = str(entry.get("worktree_id") or "").strip()
    if not wt_id or str(pane.get("worktree_id") or "").strip() != wt_id:
        return False
    entry_origin = str(entry.get("origin_env_id") or "").strip().lower()
    raw_uv = pane.get("user_vars")
    uv_origin = str(raw_uv.get("WT_ORIGIN") or "").strip().lower() if isinstance(raw_uv, Mapping) else ""
    pane_origin = str(pane.get("origin_env_id") or uv_origin or "").strip().lower()
    if pane_origin:
        return bool(entry_origin) and pane_origin == entry_origin

    pane_machine = str(pane.get("machine") or "").strip().lower()
    if not pane_machine:
        extracted_badge = extract_machine_badge(str(pane.get("tab_title") or ""))
        if extracted_badge:
            pane_machine = extracted_badge.lower()
    if pane_machine:
        entry_tag = format_machine_tag(
            str(entry.get("machine") or ""),
            str(entry.get("env") or ""),
        ).strip("[]").lower()
        if pane_machine != entry_tag:
            return False
        ambig_tags = (duplicate_tags_for_wt or {}).get(wt_id)
        if ambig_tags and entry_tag in ambig_tags:
            return False
        return True

    # Unidentified panes (no origin_env_id and no machine tag) only match unambiguous local entries.
    if explicit_origin or wt_id in duplicate_wt_ids or not bool(entry.get("is_local", True)):
        return False
    return True


def _origin_collision_sets(
    entries: Sequence[Mapping[str, Any]],
) -> tuple[set[str], dict[str, set[str]]]:
    origins_by_wt: dict[str, set[str]] = {}
    tags_by_wt: dict[str, dict[str, set[str]]] = {}
    for entry in entries:
        wt_id = str(entry.get("worktree_id") or "").strip()
        if not wt_id:
            continue
        origin = str(entry.get("origin_env_id") or "").strip().lower()
        origins_by_wt.setdefault(wt_id, set()).add(origin)
        tag = format_machine_tag(
            str(entry.get("machine") or ""),
            str(entry.get("env") or ""),
        ).strip("[]").lower()
        tags_by_wt.setdefault(wt_id, {}).setdefault(tag, set()).add(origin)
    duplicate_wt_ids = {wt for wt, origins in origins_by_wt.items() if len(origins) > 1}
    duplicate_tags: dict[str, set[str]] = {}
    for wt, tag_map in tags_by_wt.items():
        colliding = {tag for tag, origins in tag_map.items() if len(origins) > 1}
        if colliding:
            duplicate_tags[wt] = colliding
    return duplicate_wt_ids, duplicate_tags


def plan_tab_reconcile(
    entries: Sequence[Mapping[str, Any]],
    panes: Sequence[Mapping[str, Any]],
    *,
    include_remote: bool = False,
    startup_only: bool = False,
    focused_pane_ids: set[int] | frozenset[int] = frozenset(),
) -> TabReconcilePlan:
    """Compute tabs to open (background mux + parked recovery) and titles to sync."""
    panes_by_wt: dict[str, list[Mapping[str, Any]]] = {}
    tab_pane_counts: dict[tuple[int | None, int], int] = {}
    for pane in panes:
        tid = pane.get("tab_id")
        if type(tid) is int:
            raw_wid = pane.get("window_id")
            wid = raw_wid if type(raw_wid) is int else None
            tab_pane_counts[(wid, tid)] = tab_pane_counts.get((wid, tid), 0) + 1
        wt_id = str(pane.get("worktree_id") or "").strip()
        if wt_id:
            panes_by_wt.setdefault(wt_id, []).append(pane)

    duplicate_wt_ids, duplicate_tags = _origin_collision_sets(entries)
    open_bg: list[dict[str, Any]] = []
    open_parked: list[dict[str, Any]] = []
    update_titles: list[dict[str, Any]] = []
    stale_final: list[dict[str, Any]] = []
    close_duplicates: list[dict[str, Any]] = []
    seen_final_panes: set[int] = set()
    seen_dup_close_panes: set[int] = set()

    sorted_entries = sorted(entries, key=agent_sort_key)
    for entry in sorted_entries:
        wt_id = str(entry.get("worktree_id") or "").strip()
        if not wt_id:
            continue
        is_local = bool(entry.get("is_local", True))
        if not is_local and not include_remote:
            continue
        status = str(entry.get("status") or "").strip().lower()
        state = str(entry.get("state") or "").strip().lower()
        desired_title = str(entry.get("tab_title") or "").strip()
        origin_env_id = str(entry.get("origin_env_id") or "").strip().lower()
        candidates = panes_by_wt.get(wt_id) or []
        existing = [
            pane for pane in candidates
            if pane_matches_entry(
                pane,
                entry,
                duplicate_wt_ids=duplicate_wt_ids,
                duplicate_tags_for_wt=duplicate_tags,
            )
        ]
        if status in _TERMINAL_STATES or state in _TERMINAL_STATES:
            for pane in existing:
                pane_id = pane.get("pane_id")
                if type(pane_id) is int:
                    if pane_id not in seen_final_panes:
                        seen_final_panes.add(pane_id)
                        stale_final.append({
                            "op": "close",
                            "pane_id": pane_id,
                            "worktree_id": wt_id,
                            "origin_env_id": origin_env_id,
                            "machine": str(entry.get("machine") or ""),
                            "env": str(entry.get("env") or ""),
                            "status": status or state,
                            "tab_title": desired_title or str(pane.get("tab_title") or wt_id),
                            "reason": "finalized",
                        })
                    current_title = str(pane.get("tab_title") or "").strip()
                    if desired_title and current_title != desired_title:
                        update_titles.append({
                            "op": "set_title",
                            "pane_id": pane_id,
                            "worktree_id": wt_id,
                            "origin_env_id": origin_env_id,
                            "title": desired_title,
                        })
            continue

        mux_live = bool(entry.get("mux_live", False))
        cli_agent = is_cli_agent_entry(entry)

        if existing:
            # Deduplicate ONLY confirmed single-pane agent tabs across distinct tab_ids;
            # never close same-tab splits, mixed tabs, or ordinary shells inferred only by cwd.
            kept_panes = existing
            if mux_live and cli_agent and len(existing) > 1:
                from .terminal_bridge_sync import select_duplicate_agent_closes

                kept_panes, dup_closes = select_duplicate_agent_closes(
                    existing, wt_id=wt_id, origin_env_id=origin_env_id,
                    machine=str(entry.get("machine") or ""), env=str(entry.get("env") or ""),
                    is_local=is_local, tab_pane_counts=tab_pane_counts,
                    focused_pane_ids=focused_pane_ids, seen_dup_close_panes=seen_dup_close_panes,
                )
                close_duplicates.extend(dup_closes)
            from .terminal_bridge_sync import is_confirmed_agent_identity

            for pane in kept_panes:
                pane_id = pane.get("pane_id")
                current_title = str(pane.get("tab_title") or "").strip()
                # Never retitle an untitled/cwd-only ordinary shell (which would promote it
                # into a confirmed agent tab on the next reconciliation pass).
                if (
                    type(pane_id) is int
                    and desired_title
                    and current_title != desired_title
                    and is_confirmed_agent_identity(pane, wt_id)
                ):
                    update_titles.append({
                        "op": "set_title",
                        "pane_id": pane_id,
                        "worktree_id": wt_id,
                        "origin_env_id": origin_env_id,
                        "title": desired_title,
                    })
            continue

        if not cli_agent:
            continue

        recovery = bool(entry.get("recovery_candidate", False))
        startup_policy = str(entry.get("startup_policy") or "manual").strip().lower()

        if mux_live and not startup_only:
            attach_argv = entry.get("attach_argv")
            if isinstance(attach_argv, list) and attach_argv:
                open_bg.append({
                    "op": "open", "worktree_id": wt_id, "origin_env_id": origin_env_id,
                    "machine": str(entry.get("machine") or ""), "env": str(entry.get("env") or ""),
                    "is_local": is_local, "tab_title": desired_title or wt_id,
                    "started_at": str(entry.get("started_at") or ""),
                    "argv": list(attach_argv), "reason": "background-mux",
                })
        elif not mux_live and (recovery or startup_policy == "reopen-tab"):
            parked_argv = entry.get("parked_resume_argv")
            if isinstance(parked_argv, list) and parked_argv:
                open_parked.append({
                    "op": "open", "worktree_id": wt_id, "origin_env_id": origin_env_id,
                    "machine": str(entry.get("machine") or ""), "env": str(entry.get("env") or ""),
                    "is_local": is_local, "tab_title": desired_title or wt_id,
                    "started_at": str(entry.get("started_at") or ""),
                    "argv": list(parked_argv),
                    "reason": "recovery-candidate" if recovery else "reopen-tab",
                })

    return TabReconcilePlan(
        open_background_mux=tuple(open_bg),
        open_parked_recovery=tuple(open_parked),
        update_titles=tuple(update_titles),
        stale_final_tabs=tuple(stale_final),
        close_duplicate_tabs=tuple(close_duplicates),
        duplicate_wt_ids=frozenset(duplicate_wt_ids),
        duplicate_tags_for_wt=tuple((k, tuple(sorted(v))) for k, v in sorted(duplicate_tags.items())),
    )


def open_tab_idempotent(
    *,
    project: str, origin_env_id: str, worktree_id: str, argv: Sequence[str], tab_title: str,
    terminal_caller: Callable[[dict[str, Any]], dict[str, Any]],
    entry: Mapping[str, Any] | None = None,
    duplicate_wt_ids: set[str] | frozenset[str] = frozenset(),
    duplicate_tags_for_wt: Mapping[str, set[str]] | None = None,
    explicit_origin: bool = False,
    coord_db_path: Path | None = None,
) -> dict[str, Any]:
    """Open a tab with a CAS-coordinated request-bound ``operation_key`` and rediscovery."""
    from .terminal_bridge_cache import open_tab_coordinated

    return open_tab_coordinated(
        project=project, origin_env_id=origin_env_id, worktree_id=worktree_id,
        argv=argv, tab_title=tab_title, terminal_caller=terminal_caller,
        entry=entry, duplicate_wt_ids=duplicate_wt_ids,
        duplicate_tags_for_wt=duplicate_tags_for_wt, explicit_origin=explicit_origin,
        coord_db_path=coord_db_path,
    )


def apply_tab_reconcile(
    plan: TabReconcilePlan,
    *,
    project: str = "",
    dry_run: bool = True,
    terminal_caller: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute (or preview) a :class:`TabReconcilePlan` via ``terminal-control-v1``."""
    if dry_run:
        return {"ok": True, "dry_run": True, "plan": plan.to_dict(), "applied": [], "errors": []}
    caller = terminal_caller if terminal_caller is not None else call_resident_terminal_control
    dup_tags = {k: set(v) for k, v in plan.duplicate_tags_for_wt}
    applied: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    unsupported_ops: set[str] = set()
    for item in (*plan.open_background_mux, *plan.open_parked_recovery):
        res = open_tab_idempotent(
            project=project or "default", origin_env_id=str(item.get("origin_env_id") or ""),
            worktree_id=str(item["worktree_id"]), argv=item["argv"], tab_title=str(item["tab_title"]),
            terminal_caller=caller, entry=item, duplicate_wt_ids=plan.duplicate_wt_ids,
            duplicate_tags_for_wt=dup_tags, explicit_origin=bool(item.get("origin_env_id")),
        )
        if res.get("ok") is True:
            applied.append({
                "action": item["reason"],
                "worktree_id": item["worktree_id"],
                "origin_env_id": str(item.get("origin_env_id") or ""),
                "result": res,
            })
            unsupported_ops.update(op for op in (res.get("unsupported_ops") or ()) if isinstance(op, str) and op)
        else:
            err_rec: dict[str, Any] = {"action": item["reason"], "worktree_id": item["worktree_id"], "error": res.get("error")}
            if type(res.get("pane_id")) is int:
                err_rec["pane_id"] = res["pane_id"]
            errors.append(err_rec)
    for item in plan.close_duplicate_tabs:
        from .terminal_bridge_sync import revalidate_duplicate_close

        valid_close, stale_reason = revalidate_duplicate_close(
            item,
            terminal_caller=caller,
            duplicate_wt_ids=plan.duplicate_wt_ids,
            duplicate_tags_for_wt=dup_tags,
        )
        if not valid_close:
            errors.append({
                "action": "close-duplicate",
                "pane_id": item["pane_id"],
                "error": {"code": "stale-target", "message": stale_reason},
            })
            continue
        res = caller({"op": "close", "pane_id": item["pane_id"]})
        if res.get("ok") is True:
            applied.append({
                "action": "close-duplicate",
                "pane_id": item["pane_id"],
                "worktree_id": item["worktree_id"],
                "origin_env_id": str(item.get("origin_env_id") or ""),
            })
        else:
            err = res.get("error")
            if isinstance(err, Mapping) and err.get("code") == "unsupported-op":
                unsupported_ops.add("close")
            else:
                errors.append({"action": "close-duplicate", "pane_id": item["pane_id"], "error": err})
    for item in plan.update_titles:
        res = caller({"op": "set_title", "pane_id": item["pane_id"], "title": item["title"]})
        if res.get("ok") is True:
            applied.append({"action": "set_title", "pane_id": item["pane_id"], "title": item["title"]})
        else:
            err = res.get("error")
            if isinstance(err, Mapping) and err.get("code") == "unsupported-op":
                unsupported_ops.add("set_title")
            else:
                errors.append({"action": "set_title", "pane_id": item["pane_id"], "error": err})
    outcome: dict[str, Any] = {"ok": len(errors) == 0, "dry_run": False, "plan": plan.to_dict(), "applied": applied, "errors": errors}
    if unsupported_ops:
        outcome["unsupported_ops"] = sorted(unsupported_ops)
    return outcome
