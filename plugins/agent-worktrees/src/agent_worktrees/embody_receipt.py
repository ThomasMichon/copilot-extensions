"""Additive ordinary-embodiment receipts; native restart keeps its own contract."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shlex
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agent_procutil import no_window_kwargs
from yaml import YAMLError

from . import (
    activity,
    checkout_hydration_auto,
    locks,
    mux_session_options,
    output,
    reclaim,
    session_liveness,
    sessions,
    sessions_pane_retire,
    tracking,
)
from . import config as cfg
from .mux_list_result import MuxObservationUnavailable

_LAUNCH_LOG_TAIL_BYTES = 64 * 1024

_BINDING_RETRY_SECONDS = 2.0
_PROGRESS_INTERVAL_SECONDS = 15.0
_FINAL_PANE_PROBE_WINDOW_SECONDS = 2.5
_WINDOW_PANE_RE = re.compile(r"^[0-9]+\.[0-9]+$")
_CONSOLE_HELPER_NAMES = frozenset({"conhost.exe", "openconsole.exe"})
_DIRECT_COPILOT_NAMES = frozenset({"copilot", "copilot.exe"})
_PYTHON_EXE_RE = re.compile(r"^pythonw?(?:3(?:\.[0-9]+)?)?(?:\.exe)?$")
_WRAPPER_HELPER_MODULES = frozenset({
    "worktree_manager.pane_lifecycle",
    "worktree_manager.mux_callback",
})
_UNVERIFIED_HELPER_EXES = frozenset({
    "uv",
    "uv.exe",
    "agent-worktrees",
    "agent-worktrees.exe",
    "psmux",
    "psmux.exe",
    "tmux",
    "env",
})
DEFAULT_WINDOWS_WAIT_SESSION_SECONDS = 90.0
DEFAULT_POSIX_WAIT_SESSION_SECONDS = 30.0


def default_wait_timeout() -> float:
    """Return a platform-appropriate cold-start wait recommendation in seconds."""
    return (
        DEFAULT_WINDOWS_WAIT_SESSION_SECONDS
        if sys.platform == "win32"
        else DEFAULT_POSIX_WAIT_SESSION_SECONDS
    )


def wait_timeout(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be finite, nonnegative seconds") from exc
    if not math.isfinite(seconds) or seconds < 0:
        raise argparse.ArgumentTypeError("must be finite, nonnegative seconds")
    return seconds


def _observe(result: dict[str, Any], bindings: dict[Any, Any]) -> dict[str, Any]:
    observation = {"state": "unknown", "session_id": None, "session_verified": False,
                   "session_reason": "registration-unavailable", "native_process": None}
    wt_id = result.get("worktree_id")
    if not wt_id or result.get("anchor"):
        return observation
    try:
        record = tracking.load_record(cfg.tracking_dir() / f"{wt_id}.yaml")
        sid = record.resolved_head_session
        if not sid:
            return {**observation, "state": "starting", "session_reason": "unregistered"}
        if not isinstance(sid, str) or sid in (".", "..") or "/" in sid or "\\" in sid:
            return observation
        entry = record.session_entry(sid)
        expected_resume = result.get("resume_session")
        pane = result.get("new_pane")
        if result.get("created") and (
            (expected_resume and sid != expected_resume)
            or not pane or entry is None or entry.pane_id != pane
        ):
            return {**observation, "state": "starting", "session_reason": "head-not-launch"}
        observation["session_id"] = sid
        live = session_liveness.session_liveness(sid)
        if live != "live":
            return {**observation, "session_reason": f"native-{live}"}
        # A missing binding is not durable negative evidence. Rate-limit the
        # census without ignoring a binding that appears later in the wait.
        key = (sid, entry.pane_id if entry else None)
        cached = bindings.get(key)
        if key not in bindings or (isinstance(cached, float) and time.monotonic() >= cached):
            bindings[key] = time.monotonic() + _BINDING_RETRY_SECONDS
            binding = sessions.mux_binding_for_session(
                sid, expected_session_name=result.get("session"),
            )
            if binding:
                bindings[key] = binding
        else:
            binding = cached if isinstance(cached, dict) else None
        if not binding:
            return {**observation, "session_reason": "mux-binding-unconfirmed"}
        if (
            binding.get("session_name") != sessions.mux_session_name(wt_id)
            or binding.get("session_name") != result.get("session")
            or (result.get("created") and binding.get("pane_id") != pane)
        ):
            return {**observation, "session_reason": "mux-binding-mismatch"}
        # Re-read the head after the process observation; don't confirm an owner
        # replaced while the census was running.
        if tracking.load_record(cfg.tracking_dir() / f"{wt_id}.yaml").resolved_head_session != sid:
            bindings[key] = None
            return {**observation, "session_reason": "head-changed"}
        return {**observation, "state": "live", "session_verified": True,
                "session_reason": "native-mux-binding",
                "native_process": {**binding, "worktree_id": wt_id}}
    except (OSError, ValueError, AttributeError, KeyError, TypeError, RuntimeError,
            subprocess.SubprocessError, YAMLError):
        for key, candidate in bindings.items():
            if isinstance(candidate, dict):
                bindings[key] = time.monotonic() + _BINDING_RETRY_SECONDS
        return observation


def _launch_exit(worktree: str, launch_id: str, *, include_zero: bool = False) -> int | None:
    try:
        with activity.log_path().open("rb") as stream:
            end = stream.seek(0, os.SEEK_END)
            start = max(0, end - _LAUNCH_LOG_TAIL_BYTES)
            stream.seek(start)
            data = stream.read(end - start)
    except (OSError, ValueError):
        return None
    if start:
        data = data.partition(b"\n")[2]
    key = launch_id.encode("ascii")
    exits = []
    for line in data.split(b"\n")[:-1]:
        if key not in line:
            continue
        try:
            row = json.loads(line)
        except (UnicodeError, ValueError):
            continue
        if isinstance(row, dict) and (
            row.get("event"), row.get("source"), row.get("worktree_id"), row.get("launch_id")
        ) == ("pane_exited", "launcher", worktree, launch_id):
            exits.append(row.get("exit_code"))
    if len(exits) != 1:
        return None
    raw = exits[0]
    if isinstance(raw, str) and re.fullmatch(r"-?[0-9]{1,10}", raw):
        raw = int(raw)
    if type(raw) is int and (include_zero or raw != 0) and -(2**31) <= raw < 2**32:
        return raw
    return None


def _exe_basename(raw: str) -> str:
    return raw.replace("\\", "/").rsplit("/", 1)[-1].casefold()


def _split_cmdline(cmdline: str) -> list[str]:
    text = cmdline.strip()
    if not text:
        return []
    try:
        raw_tokens = shlex.split(text, posix=False)
    except ValueError:
        raw_tokens = text.split()
    tokens: list[str] = []
    for token in raw_tokens:
        if len(token) >= 2 and token[0] == token[-1] and token[0] in {'"', "'"}:
            token = token[1:-1]
        if token:
            tokens.append(token)
    return tokens


def _is_python_exe(exe: str) -> bool:
    return bool(_PYTHON_EXE_RE.fullmatch(exe))


def _is_helper_capable_exe(exe: str, *, pane_base: str) -> bool:
    return (
        _is_python_exe(exe)
        or exe in _UNVERIFIED_HELPER_EXES
        or (pane_base in {"bash", "sh"} and exe == pane_base)
    )


def _is_python_module_helper(args: list[str]) -> bool:
    if len(args) < 2 or args[0] != "-m":
        return False
    mod = args[1]
    if mod in _WRAPPER_HELPER_MODULES:
        return True
    return mod == "agent_worktrees" and args[2:4] == ["activity-log", "pane_exited"]


def _is_python_helper_args(args: list[str]) -> bool:
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok == "-m":
            return _is_python_module_helper(args[idx:])
        if tok in {"-X", "-W"}:
            idx += 2
            continue
        if tok.startswith("-") and tok not in {"-", "--", "-c"}:
            idx += 1
            continue
        if _exe_basename(tok) == "runtime_launcher.py":
            return _is_python_module_helper(args[idx + 1 :])
        return False
    return False


def _unwrap_helper_tokens(base_name: str, tokens: list[str]) -> tuple[str, list[str]]:
    exe = base_name or (_exe_basename(tokens[0]) if tokens else "")
    args = tokens[1:] if len(tokens) > 1 else []
    if exe in _CONSOLE_HELPER_NAMES:
        if len(args) >= 2 and args[0].casefold() == "--headless":
            exe = _exe_basename(args[1])
            args = args[2:]
        else:
            return exe, []
    while exe == "env" and args:
        idx = 0
        while idx < len(args):
            tok = args[idx]
            if tok == "--":
                idx += 1
                break
            if tok in {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}:
                idx += 2
                continue
            if tok.startswith("-"):
                idx += 1
                continue
            if "=" in tok and not tok.startswith("="):
                idx += 1
                continue
            break
        if idx >= len(args):
            return exe, []
        exe = _exe_basename(args[idx])
        args = args[idx + 1 :]
    if exe in {"bash", "sh"} and args:
        idx = 0
        while idx < len(args):
            tok = args[idx]
            if tok == "--":
                idx += 1
                break
            if tok == "-c":
                return exe, args
            if tok in {"-o", "+o"}:
                idx += 2
                continue
            if tok.startswith("-") or tok.startswith("+"):
                idx += 1
                continue
            break
        if idx < len(args) and _exe_basename(args[idx]) in {
            "agent-worktrees",
            "agent-worktrees.sh",
        }:
            exe = "agent-worktrees"
            args = args[idx + 1 :]
    return exe, args


def _is_wrapper_helper_tokens(base_name: str, tokens: list[str]) -> bool:
    """True for post-exit/lifecycle helpers spawned by pane-wrapper.{ps1,sh}."""
    exe, args = _unwrap_helper_tokens(base_name, tokens)
    if _is_python_exe(exe):
        return _is_python_helper_args(args)
    if exe in {"uv", "uv.exe"} and args and args[0] == "run":
        idx = 1
        while idx < len(args):
            tok = args[idx]
            if tok == "--":
                idx += 1
                break
            if tok in {"--project", "--directory", "-p", "--python", "--with", "--from"}:
                idx += 2
                continue
            if tok == "-m":
                break
            if tok.startswith("-"):
                idx += 1
                continue
            break
        return _is_python_module_helper(args[idx:])
    if exe in {"agent-worktrees", "agent-worktrees.exe"}:
        idx = 0
        while idx < len(args):
            tok = args[idx]
            if tok in {"-p", "--project"}:
                idx += 2
                continue
            if tok.startswith("-"):
                idx += 1
                continue
            break
        return args[idx : idx + 2] == ["activity-log", "pane_exited"]
    if exe in {"psmux", "psmux.exe", "tmux"}:
        idx = 0
        while idx < len(args):
            tok = args[idx]
            if tok in {"-L", "-S", "-f", "-T"}:
                idx += 2
                continue
            if tok.startswith("-"):
                idx += 1
                continue
            break
        return idx < len(args) and args[idx] == "display-message"
    return False


def _is_wrapper_subshell(base_name: str, tokens: list[str]) -> bool:
    if base_name not in {"bash", "sh"} or len(tokens) < 2:
        return False
    idx = 1
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--":
            idx += 1
            break
        if tok == "-c":
            return False
        if tok in {"-o", "+o"}:
            idx += 2
            continue
        if tok.startswith("-") or tok.startswith("+"):
            idx += 1
            continue
        break
    return idx < len(tokens) and _exe_basename(tokens[idx]) == "pane-wrapper.sh"


def _process_cmdline_tokens(pid: int, info: dict[str, Any]) -> tuple[list[str] | None, bool]:
    for key in ("cmd", "cmdline"):
        raw_existing = info.get(key)
        if isinstance(raw_existing, str) and raw_existing.strip():
            return _split_cmdline(raw_existing), False
    if sys.platform == "win32":
        from . import windows_process_census

        raw_win = windows_process_census.command_line(pid)
        return (_split_cmdline(raw_win) if raw_win else None), True
    if sys.platform == "darwin":
        return None, False
    try:
        raw_bytes = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return None, True
    parts = [part.decode("utf-8", errors="replace") for part in raw_bytes.split(b"\x00") if part]
    return (parts or None), True


def _build_process_table(timeout: float = 2.0) -> dict[int, dict[str, Any]]:
    """Return a cross-platform ``pid -> {ppid, name, cmd}`` process table."""
    if sys.platform == "darwin":
        try:
            proc = subprocess.run(
                ["ps", "-axo", "pid=,ppid=,args="],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                stdin=subprocess.DEVNULL,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return {}
        if proc.returncode != 0:
            return {}
        table: dict[int, dict[str, Any]] = {}
        for raw_line in (proc.stdout or "").splitlines():
            parts = raw_line.strip().split(None, 2)
            if len(parts) < 3:
                continue
            try:
                pid = int(parts[0])
                ppid = int(parts[1])
            except ValueError:
                continue
            if pid <= 0:
                continue
            cmdline = parts[2].strip()
            tokens = _split_cmdline(cmdline)
            name = _exe_basename(tokens[0] if tokens else cmdline)
            table[pid] = {"ppid": ppid, "name": name, "cmd": cmdline}
        return table
    return reclaim.build_process_table()


def _is_direct_copilot_root(pane_pid: int, table: dict[int, dict[str, Any]]) -> bool:
    """True only when ``pane_pid``'s own executable is ``copilot``, not a shell wrapper."""
    info = table.get(pane_pid)
    if not isinstance(info, dict):
        return False
    return _exe_basename(str(info.get("name") or "")) in _DIRECT_COPILOT_NAMES


def _active_launch_pids(pane_pid: int, *, timeout: float = 2.0) -> list[int]:
    """Return live launched workload PIDs, excluding post-exit wrapper helpers."""
    table = _build_process_table(timeout=timeout)
    if not table:
        return []
    if _is_direct_copilot_root(pane_pid, table):
        return [pane_pid]
    pane_info = table.get(pane_pid) or {}
    pane_base = _exe_basename(str(pane_info.get("name") or ""))
    children_by_ppid: dict[int, list[int]] = {}
    for pid, info in table.items():
        ppid = info.get("ppid")
        if isinstance(ppid, int) and ppid > 0:
            children_by_ppid.setdefault(ppid, []).append(pid)
    active: list[int] = []
    seen = {pane_pid}
    queue: list[tuple[int, bool]] = [(pane_pid, False)]
    is_win = sys.platform == "win32"
    while queue and len(seen) < 256:
        parent, parent_is_wrapper_subshell = queue.pop(0)
        parent_win_start = sessions._windows_process_start_time(parent) if is_win else None
        for child in children_by_ppid.get(parent, ()):
            if child in seen:
                continue
            if is_win:
                child_win_start = sessions._windows_process_start_time(child)
                if (
                    parent_win_start is None
                    or child_win_start is None
                    or parent_win_start > child_win_start
                ):
                    continue
            child_start = locks.process_start_time(child)
            if not child_start:
                continue
            seen.add(child)
            info = table.get(child) or {}
            base_name = _exe_basename(str(info.get("name") or ""))
            tokens, read_from_os = _process_cmdline_tokens(child, info)
            if read_from_os and locks.process_start_time(child) != child_start:
                continue
            if tokens is not None and _is_wrapper_helper_tokens(base_name, tokens):
                continue
            if base_name in _CONSOLE_HELPER_NAMES:
                queue.append((child, False))
                continue
            if tokens is not None and _is_wrapper_subshell(base_name, tokens):
                queue.append((child, True))
                continue
            if (
                parent_is_wrapper_subshell
                and base_name == "sleep"
                and (tokens is None or tokens[1:] == ["0.05"])
            ):
                continue
            if tokens is None and _is_helper_capable_exe(base_name, pane_base=pane_base):
                continue
            queue.append((child, False))
            active.append(child)
    return active


def observe_starting_pane(
    session_name: str,
    pane_id: str,
    *,
    mux: str | None = None,
    timeout: float = 2.0,
) -> dict[str, Any]:
    """Verify exact ``(session_name, pane_id)`` liveness and ongoing launch activity.

    Fails closed on ambiguous matches, unrelated panes, dead panes, exited PIDs,
    post-exit diagnostic wrappers with no live launched child, malformed mux
    output, or unavailable mux queries.
    """
    base: dict[str, Any] = {
        "status": "unavailable",
        "session_name": session_name,
        "pane_id": pane_id,
        "window_pane": None,
        "process_alive": False,
        "launch_active": False,
    }
    if not session_name or not pane_id:
        return {**base, "status": "ambiguous"}
    mux_bin = mux or sessions_pane_retire._mux_bin()
    pane_format = (
        "#{session_name}|#{pane_id}|#{window_index}.#{pane_index}"
        "|#{pane_pid}|#{pane_dead}|#{pane_current_command}"
    )
    try:
        proc = subprocess.run(
            [mux_bin, "list-panes", "-a", "-F", pane_format],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            check=False,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return base
    if proc.returncode != 0:
        return base

    matches: list[tuple[str, str, str, str, str, str]] = []
    for raw_line in (proc.stdout or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        fields = line.split("|", 5)
        if len(fields) != 6:
            continue
        row_session, row_pane, window_pane, pid_raw, dead_raw, cmd = fields
        if row_session == session_name and row_pane == pane_id:
            matches.append((row_session, row_pane, window_pane, pid_raw, dead_raw, cmd))

    if not matches:
        return {**base, "status": "absent"}
    if len(matches) > 1:
        return {**base, "status": "ambiguous", "match_count": len(matches)}

    _row_session, _row_pane, window_pane, pid_raw, dead_raw, cmd = matches[0]
    valid_wp = window_pane if _WINDOW_PANE_RE.fullmatch(window_pane) else None
    if dead_raw == "1":
        return {**base, "status": "dead", "window_pane": valid_wp}
    if dead_raw != "0":
        return {**base, "status": "unknown", "window_pane": valid_wp}
    try:
        pane_pid = int(pid_raw)
    except ValueError:
        return {**base, "status": "unknown", "window_pane": valid_wp}
    if pane_pid <= 0:
        return {**base, "status": "unknown", "window_pane": valid_wp}
    start_time = locks.process_start_time(pane_pid)
    if not start_time:
        return {**base, "status": "exited", "window_pane": valid_wp, "pane_pid": pane_pid}
    active_pids = _active_launch_pids(pane_pid, timeout=timeout)
    if not active_pids:
        return {
            "status": "wrapper-idle",
            "session_name": session_name,
            "pane_id": pane_id,
            "window_pane": valid_wp,
            "pane_pid": pane_pid,
            "pane_start_time": start_time,
            "pane_current_command": cmd or None,
            "process_alive": True,
            "launch_active": False,
        }
    return {
        "status": "live",
        "session_name": session_name,
        "pane_id": pane_id,
        "window_pane": valid_wp,
        "pane_pid": pane_pid,
        "pane_start_time": start_time,
        "pane_current_command": cmd or None,
        "active_pids": active_pids,
        "process_alive": True,
        "launch_active": True,
    }


def build_diagnostic_hints(
    result: dict[str, Any],
    *,
    pane_observation: dict[str, Any] | None = None,
    mux: str | None = None,
) -> dict[str, Any]:
    """Build exact read-only inspection commands targeting the launched pane."""
    mux_bin = mux or sessions_pane_retire._mux_bin()
    is_psmux = mux_session_options._is_psmux_binary(mux_bin)
    session = result.get("session")
    wt_id = result.get("worktree_id")
    window_pane: str | None = None
    if (
        isinstance(pane_observation, dict)
        and isinstance(session, str)
        and pane_observation.get("session_name") == session
    ):
        raw_wp = pane_observation.get("window_pane")
        if isinstance(raw_wp, str) and _WINDOW_PANE_RE.fullmatch(raw_wp):
            window_pane = raw_wp
    commands: list[str] = []
    if isinstance(session, str) and session:
        if is_psmux:
            target = f"{session}:{window_pane}" if window_pane else session
            commands.append(f"psmux capture-pane -p -t {target} -S -15")
        else:
            target = f"={session}:{window_pane}" if window_pane else f"={session}"
            commands.append(f"tmux capture-pane -p -t {target} -S -15")
    if isinstance(wt_id, str) and wt_id and not result.get("anchor"):
        commands.append(f"agent-worktrees head-session --worktree-id {wt_id} --json")
    return {
        "diagnostic_command": commands[0] if commands else None,
        "inspect_commands": commands,
    }


def _apply_launch_exit(
    result: dict[str, Any], receipt: dict[str, Any], code: int,
) -> int:
    path = str(activity.log_path())
    receipt.update(
        state="launch-failed",
        session_wait="exited",
        session_reason="launch-exited",
        exit_code=code,
        launch_log_path=path,
    )
    if code == 0:
        result.update(
            ok=False,
            error=f"Launch exited with code 0 before native session confirmation. See {path}.",
        )
        return 3
    result.update(ok=False, error=f"Launch exited with code {code}. See {path}.")
    return code if 1 <= code <= 255 else 4


def launch_environment(target: dict[str, Any], env: dict[str, str]) -> dict[str, str]:
    if not (launch_id := target.get("launch_exit_observation_id")):
        return env
    return {**env, "WORKTREE_LAUNCH_ID": launch_id}


def run(args: argparse.Namespace, operation: Callable[[dict[str, Any]], int]) -> int:
    timeout = getattr(args, "wait_session_timeout", 0.0) or 0.0
    if not math.isfinite(timeout) or timeout < 0:
        return output._json_error("--wait-session-timeout must be finite and nonnegative", 2)
    launch_id = uuid.uuid4().hex if timeout and not getattr(args, "anchor", False) else None
    target: dict[str, Any] = {"launch_exit_observation_id": launch_id} if launch_id else {}
    with output.capture_json_output() as captured, output.stdout_to_stderr():
        # Common entry: a dehydrated target is recreated before any policy or CWD use.
        if (refused := checkout_hydration_auto.embody_error(args)) is not None:
            rc = checkout_hydration_auto.json_refusal(refused)
        else:
            try:
                rc = operation(target)
            except MuxObservationUnavailable as exc:
                rc = output._json_error(str(exc), exit_code=1)
    result = json.loads(captured.getvalue())
    target.pop("launch_exit_observation_id", None)
    result = {**target, **result}
    result.setdefault("ok", rc == 0)
    if isinstance(result.get("worktree"), dict):
        result.setdefault("worktree_id", result["worktree"].get("id"))
        result.setdefault("work_dir", result["worktree"].get("path"))
    action = (
        "dry-run" if result.get("dry_run") else
        "reuse" if result.get("created") is False else
        ("resume" if result.get("resume_session") else "create") if (
            result.get("created") and result.get("session")
        ) else
        "attempted" if result.get("launch_attempted") else "not-started"
    )
    state = "not-started" if action == "not-started" else "launch-failed" if rc else "dry-run"
    receipt: dict[str, Any] = {"embody_receipt": {"schema": "agent-worktrees.embody", "version": 1,
                                 "supports_wait_session": True},
               "launch_action": action, "state": state,
               "session_id": None, "session_verified": False,
               "session_reason": state,
               "native_process": None, "session_wait": "not-requested"}
    if action in ("reuse", "resume", "create"):
        receipt.update(state="unknown", session_reason="registration-unavailable")
        wait_started = time.monotonic()
        deadline = wait_started + (timeout if not rc else 0)
        bindings: dict[Any, Any] = {}
        waiting = bool(timeout and not rc)
        next_exit_read = 0.0
        next_progress = wait_started + _PROGRESS_INTERVAL_SECONDS
        pane_obs: dict[str, Any] | None = None
        wt_id = result.get("worktree_id")
        session_name = result.get("session")
        pane_id = result.get("new_pane")
        eligible_startup_target = (
            action in {"create", "resume"}
            and bool(result.get("created"))
            and not result.get("anchor")
            and isinstance(wt_id, str)
            and bool(wt_id)
            and isinstance(session_name, str)
            and session_name == sessions.mux_session_name(wt_id)
            and isinstance(pane_id, str)
            and bool(pane_id)
        )
        probe_window = min(
            _FINAL_PANE_PROBE_WINDOW_SECONDS,
            max(0.35, timeout * 0.25),
        )

        def _maybe_sample_pane(now_value: float) -> float:
            nonlocal pane_obs
            rem = deadline - now_value
            if (
                waiting
                and pane_obs is None
                and eligible_startup_target
                and 0 < rem <= probe_window
                and (
                    receipt["state"] == "starting"
                    or receipt["session_reason"] == "mux-binding-unconfirmed"
                )
            ):
                assert isinstance(session_name, str) and isinstance(pane_id, str)
                pane_obs = observe_starting_pane(
                    session_name, pane_id, timeout=min(2.0, max(0.1, rem)),
                )
                return time.monotonic()
            return now_value

        while True:
            # Reserve time for the exact-pane sample before starting another
            # potentially blocking registration read inside the final window.
            if waiting:
                _maybe_sample_pane(time.monotonic())
            if not waiting or time.monotonic() < deadline:
                observation = _observe(result, bindings)
                if (
                    not waiting
                    or time.monotonic() < deadline
                    or not observation["session_verified"]
                ):
                    receipt.update(observation)
                if receipt["session_verified"]:
                    if waiting:
                        receipt["session_wait"] = "confirmed"
                    break
            remaining = deadline - time.monotonic()
            if (
                waiting and action in {"resume", "create"}
                and launch_id and result.get("worktree_id") and not result.get("anchor")
                and (remaining <= 0 or time.monotonic() >= next_exit_read)
            ):
                code = _launch_exit(
                    result["worktree_id"], launch_id, include_zero=(remaining <= 0),
                )
                next_exit_read = time.monotonic() + 1.0
                if code is not None:
                    receipt["startup_in_progress"] = False
                    rc = _apply_launch_exit(result, receipt, code)
                    break
            now_mono = _maybe_sample_pane(time.monotonic())
            remaining = deadline - now_mono
            if remaining <= 0:
                if (
                    waiting and action in {"resume", "create"}
                    and launch_id and result.get("worktree_id") and not result.get("anchor")
                ):
                    code = _launch_exit(result["worktree_id"], launch_id, include_zero=True)
                    if code is not None:
                        receipt["startup_in_progress"] = False
                        rc = _apply_launch_exit(result, receipt, code)
                break
            if waiting and now_mono >= next_progress:
                elapsed = max(0.0, now_mono - wait_started)
                sess_label = result.get("session") or result.get("worktree_id") or "target"
                pane_label = result.get("new_pane") or "pane"
                sys.stderr.write(
                    f"[embody] waiting for native session registration on {sess_label} "
                    f"({pane_label}) ({elapsed:.0f}s/{timeout:g}s elapsed; "
                    f"state={receipt['state']}, reason={receipt['session_reason']})\n"
                )
                sys.stderr.flush()
                next_progress = now_mono + _PROGRESS_INTERVAL_SECONDS
            time.sleep(min(0.3, remaining))
        if waiting and not rc and not receipt["session_verified"]:
            if pane_obs is not None:
                receipt["pane_observation"] = pane_obs
            hints = build_diagnostic_hints(result, pane_observation=pane_obs)
            receipt.update(hints)
            diag = hints.get("diagnostic_command")
            inspect_suffix = f" Inspect with: {diag}" if diag else ""
            if (
                pane_obs is not None
                and eligible_startup_target
                and (
                    receipt["state"] == "starting"
                    or receipt["session_reason"] == "mux-binding-unconfirmed"
                )
                and pane_obs.get("status") == "live"
                and pane_obs.get("process_alive") is True
                and pane_obs.get("launch_active") is True
                and pane_obs.get("session_name") == session_name
                and pane_obs.get("pane_id") == pane_id
            ):
                receipt["state"] = "starting"
                receipt["session_verified"] = False
                receipt["session_wait"] = "startup-in-progress"
                receipt["startup_in_progress"] = True
                result["ok"] = True
                result["note"] = (
                    f"Exact pane {session_name} ({pane_id}, pid={pane_obs['pane_pid']}) is "
                    f"live and still starting after the {timeout:g}s observation deadline; "
                    "native session registration and any staged prompt remain unconfirmed. "
                    "Do not create another process or resend an unconfirmed prompt."
                    f"{inspect_suffix}"
                )
            else:
                receipt["session_wait"] = "timeout"
                receipt["startup_in_progress"] = False
                result["ok"] = False
                result["error"] = (
                    "Native session was not confirmed before the observation deadline; "
                    "launch may have occurred. Inspect this target before retrying; "
                    "do not create another process or resend an unconfirmed prompt."
                    f"{inspect_suffix}"
                )
                rc = 3
    output._json_output({**result, **receipt})
    return rc
