"""WezTerm + Worktree Manager terminal bridge over local ``status-monitor`` feeds.

Reads local ``worktrees-read`` and mirrored ``fleet-mirror-read`` state from
the resident ``status-monitor`` loopback endpoint (<10 ms warm read, zero SSH),
formats compact tab titles, builds direct ``psmux``/``tmux``/``ssh -t`` attach
and safe parked recovery-resume commands, and plans/applies tab reconciliation
through ``terminal-control-v1``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import select
import socket
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from machine_transport import resolve_machine_selection, resolve_ssh_target

from . import agent_plugin_runtime, harness_state, machine_roster, remote_terminal_launch
from .worktree_reporting_contract import parse_reporting_context

_MAX_FRAME_BYTES = 256 * 1024
_MAX_SNAPSHOT_BYTES = 16 * 1024 * 1024
_SNAPSHOT_ACTIONS = frozenset({"worktrees-read", "fleet-mirror-read"})
_DEFAULT_TIMEOUT_S = 2.0
_MAX_TAB_TITLE_LEN = 96
_PULSE_FRESH_SECS = 90.0

_SAFE_MUX_SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SAFE_PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_SAFE_WORKTREE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_BADGE_PREFIX_RE = re.compile(r"^\s*\[([^\]]{1,48})\]")

_TERMINAL_STATES = frozenset({"completed", "finalized", "archived", "removed", "merged", "closed"})
_ATTENTION_STATES = frozenset({"attention", "needs_attention", "blocked", "conflict", "error", "failed"})
_ACTIVE_STATES = frozenset({"active", "working", "in_progress", "running", "dirty"})

# Unicode status glyphs matching the terminal UX spec.
GLYPH_DIRTY = "\u271a"    # ✚ active / uncommitted changes
GLYPH_CLEAN = "\u2713"    # ✓ clean / idle
GLYPH_ATTN = "\u26a0"     # ⚠ needs attention / conflict / error
GLYPH_PARKED = "\u23f8"   # ⏸ parked recovery candidate
GLYPH_PULSE = "\u27f3"    # ⟳ live pulse (agent actively running)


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
    slot = agent_plugin_runtime.resolve_installed_plugin_slot("agent-worktrees")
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


def format_machine_tag(machine: str, env: str = "") -> str:
    """Render a compact, collision-resistant, non-ID-shaped machine/environment badge."""
    clean_machine = re.sub(r"[^A-Za-z0-9._-]+", "", (machine or "").strip()) or "unknown"
    if len(clean_machine) > 12:
        suffix = hashlib.sha256(clean_machine.lower().encode("utf-8")).hexdigest()[:4]
        clean_machine = f"{clean_machine[:7]}~{suffix}"
    clean_env = (env or "").strip().lower()
    if clean_env in {"win", "windows", "win32"}:
        env_short = "win"
    elif clean_env == "wsl":
        env_short = "WSL"
    elif clean_env == "linux":
        env_short = "lin"
    elif clean_env:
        env_short = re.sub(r"[^A-Za-z0-9]+", "", clean_env)[:4] or "env"
    else:
        env_short = "env"
    # Always include '/<env>' so machine names resembling worktree IDs (e.g. node-a-1234)
    # are never misparsed as a canonical worktree ID by terminal-control-v1 or Lua.
    return f"[{clean_machine}/{env_short}]"


def derive_codename_and_id4(worktree_id: str, codename: str = "") -> tuple[str, str]:
    """Split a canonical ``<slug>-<hex4>[-k]`` worktree ID into ``(codename, id4)``."""
    wt = (worktree_id or "").strip()
    base = wt[:-2] if wt.endswith("-k") else wt
    parts = base.rsplit("-", 1)
    if len(parts) == 2 and len(parts[1]) == 4 and all(c in "0123456789abcdefABCDEF" for c in parts[1]):
        derived_codename = codename.strip() or parts[0]
        return derived_codename, parts[1].lower()
    return (codename.strip() or wt), wt[-4:] if len(wt) >= 4 else wt


def disposition_glyph(
    *,
    state: str,
    dirty: bool,
    recovery_candidate: bool,
    mux_live: bool,
) -> str:
    """Choose the single-character disposition indicator for a tab title."""
    norm_state = (state or "").strip().lower()
    if recovery_candidate and not mux_live:
        return GLYPH_PARKED
    if norm_state in _ATTENTION_STATES:
        return GLYPH_ATTN
    if dirty or norm_state in _ACTIVE_STATES:
        return GLYPH_DIRTY
    return GLYPH_CLEAN


def format_tab_title(
    *,
    machine: str,
    env: str,
    worktree_id: str,
    codename: str = "",
    state: str = "",
    dirty: bool = False,
    live_pulse: bool = False,
    recovery_candidate: bool = False,
    mux_live: bool = False,
) -> str:
    """Format a monitor-facing dynamic tab title that always preserves canonical ``worktree_id``."""
    tag = format_machine_tag(machine, env)
    wt = re.sub(r"[\r\n\t\x00]+", " ", (worktree_id or "").strip()).strip()
    extra_codename = re.sub(r"[\r\n\t\x00]+", " ", (codename or "").strip()).strip()
    glyph = disposition_glyph(
        state=state, dirty=dirty, recovery_candidate=recovery_candidate, mux_live=mux_live,
    )
    tail = f" {glyph} {GLYPH_PULSE}" if live_pulse else f" {glyph}"
    # Always preserve the complete canonical worktree_id token (including -k and timestamped IDs)
    # so terminal-control-v1's infer_worktree_id() never rejects or mis-resolves the pane.
    base_title = f"{tag} {wt}{tail}".strip()
    if extra_codename and extra_codename not in wt:
        candidate = f"{tag} {extra_codename} {wt}{tail}".strip()
        if len(candidate) <= _MAX_TAB_TITLE_LEN:
            return candidate
    return base_title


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

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["attach_argv"] = list(self.attach_argv)
        data["parked_resume_argv"] = (
            list(self.parked_resume_argv) if self.parked_resume_argv is not None else None
        )
        return data


def _validate_safe_token(value: str, pattern: re.Pattern[str], label: str) -> str:
    text = (value or "").strip()
    if not pattern.fullmatch(text):
        raise ValueError(f"invalid {label}: {value!r}")
    return text


def build_direct_attach_argv(
    *,
    project: str,
    worktree_id: str,
    is_local: bool,
    env: str,
    mux_session: str | None,
    mux_live: bool,
    ssh_alias: str | None = None,
    ssh_shell: str | None = None,
    local_mux_bin: str | None = None,
    project_command: str | None = None,
) -> list[str]:
    """Build a direct zero-Picker attach command for a local or remote worktree."""
    safe_project = _validate_safe_token(project, _SAFE_PROJECT_RE, "project")
    safe_wt = _validate_safe_token(worktree_id, _SAFE_WORKTREE_ID_RE, "worktree_id")
    norm_env = (env or "").strip().lower()
    is_windows = norm_env in {"win", "windows"} or (not norm_env and os.name == "nt")

    if mux_live and mux_session:
        safe_session = _validate_safe_token(mux_session, _SAFE_MUX_SESSION_RE, "mux_session")
        if is_local:
            mux_bin = local_mux_bin or ("psmux" if is_windows else "tmux")
            # psmux rejects tmux's '=' exact-match prefix; use bare targets for psmux.
            is_psmux = Path(mux_bin).stem.lower() == "psmux"
            target = safe_session if is_psmux else f"={safe_session}"
            return [mux_bin, "attach-session", "-t", target]
        alias = (ssh_alias or "").strip()
        if alias and not alias.startswith("-") and not any(ch.isspace() for ch in alias):
            shell = (ssh_shell or ("pwsh" if is_windows else "bash")).strip().lower()
            if shell in {"pwsh", "powershell", "pwsh.exe", "powershell.exe"}:
                remote_cmd = remote_terminal_launch.shell_command(
                    shell, ["psmux", "attach-session", "-t", safe_session],
                )
            else:
                remote_cmd = remote_terminal_launch.shell_command(
                    shell, ["tmux", "attach-session", "-t", f"={safe_session}"],
                )
            return ["ssh", "-t", alias, remote_cmd]
        return []

    if is_local:
        cmd = (project_command or safe_project).strip()
        return [cmd, "--worktree-id", safe_wt]

    alias = (ssh_alias or "").strip()
    if alias and not alias.startswith("-") and not any(ch.isspace() for ch in alias):
        shell = (ssh_shell or ("pwsh" if is_windows else "bash")).strip().lower()
        remote_cmd = remote_terminal_launch.shell_command(
            shell, [safe_project, "--worktree-id", safe_wt],
        )
        return ["ssh", "-t", alias, remote_cmd]

    # Remote destination without a usable SSH profile must not silently launch locally.
    return []


def build_parked_resume_argv(
    *,
    project: str,
    worktree_id: str,
    machine: str = "",
    title: str = "",
    origin_env_id: str = "",
    ssh_alias: str | None = None,
    ssh_shell: str | None = None,
    manager_command: Sequence[str] | None = None,
) -> list[str]:
    """Build a safe parked-tab prompt command that waits for explicit one-key Resume."""
    safe_project = _validate_safe_token(project, _SAFE_PROJECT_RE, "project")
    safe_wt = _validate_safe_token(worktree_id, _SAFE_WORKTREE_ID_RE, "worktree_id")
    base = list(manager_command) if manager_command else [sys.executable, "-m", "worktree_manager"]
    argv = [*base, "terminal", "parked-prompt", "--project", safe_project, "--worktree-id", safe_wt]
    if machine.strip():
        argv.extend(["--machine", machine.strip()])
    if origin_env_id.strip():
        argv.extend(["--origin-env-id", origin_env_id.strip()])
    if ssh_alias and ssh_shell:
        argv.extend(["--ssh-alias", ssh_alias.strip(), "--ssh-shell", ssh_shell.strip()])
    clean_title = re.sub(r"[\r\n\t\x00]+", " ", title or "").strip()
    if clean_title:
        argv.extend(["--title", clean_title[:120]])
    return argv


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
    )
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
        )
    )
    is_terminal = lifecycle_status in _TERMINAL_STATES or disposition_state in _TERMINAL_STATES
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
                ssh_alias=None if is_local else ssh_alias,
                ssh_shell=None if is_local else ssh_shell,
                manager_command=manager_command,
            )
        )
        if needs_parked
        else None
    )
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
            0 if e.mux_live else (1 if e.recovery_candidate else 2),
            e.machine.lower(),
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
    duplicate_wt_ids: frozenset[str] = frozenset()
    duplicate_tags_for_wt: tuple[tuple[str, tuple[str, ...]], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "open_background_mux": list(self.open_background_mux),
            "open_parked_recovery": list(self.open_parked_recovery),
            "update_titles": list(self.update_titles),
        }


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
        badge_match = _BADGE_PREFIX_RE.match(str(pane.get("tab_title") or ""))
        if badge_match:
            pane_machine = badge_match.group(1).strip().lower()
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
) -> TabReconcilePlan:
    """Compute tabs to open (background mux + parked recovery) and titles to sync."""
    panes_by_wt: dict[str, list[Mapping[str, Any]]] = {}
    for pane in panes:
        wt_id = str(pane.get("worktree_id") or "").strip()
        if wt_id:
            panes_by_wt.setdefault(wt_id, []).append(pane)

    duplicate_wt_ids, duplicate_tags = _origin_collision_sets(entries)
    open_bg: list[dict[str, Any]] = []
    open_parked: list[dict[str, Any]] = []
    update_titles: list[dict[str, Any]] = []

    for entry in entries:
        wt_id = str(entry.get("worktree_id") or "").strip()
        if not wt_id:
            continue
        is_local = bool(entry.get("is_local", True))
        if not is_local and not include_remote:
            continue
        status = str(entry.get("status") or "").strip().lower()
        state = str(entry.get("state") or "").strip().lower()
        if status in _TERMINAL_STATES or state in _TERMINAL_STATES:
            continue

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
        if existing:
            for pane in existing:
                pane_id = pane.get("pane_id")
                current_title = str(pane.get("tab_title") or "").strip()
                if type(pane_id) is int and desired_title and current_title != desired_title:
                    update_titles.append({
                        "op": "set_title",
                        "pane_id": pane_id,
                        "worktree_id": wt_id,
                        "origin_env_id": origin_env_id,
                        "title": desired_title,
                    })
            continue

        mux_live = bool(entry.get("mux_live", False))
        recovery = bool(entry.get("recovery_candidate", False))
        startup_policy = str(entry.get("startup_policy") or "manual").strip().lower()

        if mux_live and not startup_only:
            attach_argv = entry.get("attach_argv")
            if isinstance(attach_argv, list) and attach_argv:
                open_bg.append({
                    "op": "open", "worktree_id": wt_id, "origin_env_id": origin_env_id,
                    "machine": str(entry.get("machine") or ""), "env": str(entry.get("env") or ""),
                    "is_local": is_local, "tab_title": desired_title or wt_id,
                    "argv": list(attach_argv), "reason": "background-mux",
                })
        elif not mux_live and (recovery or startup_policy == "reopen-tab"):
            parked_argv = entry.get("parked_resume_argv")
            if isinstance(parked_argv, list) and parked_argv:
                open_parked.append({
                    "op": "open", "worktree_id": wt_id, "origin_env_id": origin_env_id,
                    "machine": str(entry.get("machine") or ""), "env": str(entry.get("env") or ""),
                    "is_local": is_local, "tab_title": desired_title or wt_id,
                    "argv": list(parked_argv),
                    "reason": "recovery-candidate" if recovery else "reopen-tab",
                })

    return TabReconcilePlan(
        open_background_mux=tuple(open_bg),
        open_parked_recovery=tuple(open_parked),
        update_titles=tuple(update_titles),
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
            applied.append({"action": item["reason"], "worktree_id": item["worktree_id"], "result": res})
            unsupported_ops.update(op for op in (res.get("unsupported_ops") or ()) if isinstance(op, str) and op)
        else:
            err_rec: dict[str, Any] = {"action": item["reason"], "worktree_id": item["worktree_id"], "error": res.get("error")}
            if type(res.get("pane_id")) is int:
                err_rec["pane_id"] = res["pane_id"]
            errors.append(err_rec)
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
