"""Terminal backend protocol, pane normalization, and headless WezTerm CLI backend."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import unquote, urlparse

from agent_procutil import no_window_kwargs

from . import terminal_control_wezterm_launch as _wez_launch
from . import worktree_naming

DEFAULT_COMMAND_TIMEOUT_S = 5.0
ENV_WEZTERM_BIN = "AGENT_WORKTREES_WEZTERM_BIN"
_MIN_OPTIONAL_STAGE_BUDGET_S = 0.15
_NESTED_MUX_ENV_VARS = _wez_launch.NESTED_MUX_ENV_VARS

_TOKEN_TRIM = "[](){}<>,;:\"'`|"
_WORKTREES_PATH_RE = re.compile(
    r"(?:^|[\\/])(?:\.worktrees[\\/][^\\/]+[\\/]|[^\\/]+\.worktrees[\\/])"
    r"([a-z0-9][a-z0-9._-]{2,63})(?:[\\/]|$)",
    re.IGNORECASE,
)
_MACHINE_TAG_RE = re.compile(r"^\s*\[([A-Za-z0-9._~/-]{1,32})\]")
_INLINE_MACHINE_TAG_RE = re.compile(r"(?:^|\s)\[([A-Za-z0-9._~-]+/[A-Za-z0-9._-]{1,16})\](?=\s|$)")

SubprocessRunner = Callable[..., subprocess.CompletedProcess[str]]


def _classify_canonical_worktree_token(token: str) -> tuple[str, str] | None:
    """Validate one candidate token and return ``(kind, cleaned)`` where kind is timestamped/codename."""
    cleaned = token.strip(_TOKEN_TRIM)
    if not cleaned:
        return None
    if cleaned.startswith("wt-"):
        cleaned = cleaned[3:]
        if not cleaned:
            return None
    base = cleaned[:-2] if cleaned.endswith("-k") else cleaned
    if worktree_naming.parse_session_worktree_id(base) is not None:
        return "timestamped", cleaned
    if worktree_naming.parse_codename_session_worktree_id(base) is not None:
        return "codename", cleaned
    return None


def _parse_canonical_worktree_token(token: str) -> str | None:
    """Validate one candidate token against canonical codename/timestamped ID formats."""
    parsed = _classify_canonical_worktree_token(token)
    return parsed[1] if parsed is not None else None


class TerminalControlError(Exception):
    """Structured error raised by terminal-control validation or backend execution."""

    def __init__(self, message: str, *, code: str = "invalid-request", obsolete: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.obsolete = obsolete


def normalize_pane_cwd(raw_cwd: str) -> str:
    """Normalize a terminal-reported working directory (including ``file://`` URIs)."""
    text = raw_cwd.strip()
    if not text:
        return ""
    if text.lower().startswith("file://"):
        parsed = urlparse(text)
        path = unquote(parsed.path or "")
        if len(path) >= 3 and path[0] == "/" and path[2] == ":" and path[1].isalpha():
            path = path[1:]
        return path
    return text


def infer_worktree_id(
    *,
    tab_title: str = "",
    title: str = "",
    cwd: str = "",
    user_vars: Mapping[str, Any] | None = None,
) -> str | None:
    """Best-effort worktree ID extraction from terminal pane metadata."""
    if isinstance(user_vars, Mapping):
        for key in ("WT_ID", "WORKTREE_ID", "AGENT_WORKTREE_ID"):
            raw = user_vars.get(key)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    for candidate in (tab_title, title):
        if not candidate:
            continue
        first_codename: str | None = None
        for token in candidate.split():
            classified = _classify_canonical_worktree_token(token)
            if classified is None:
                continue
            kind, parsed = classified
            if kind == "timestamped":
                return parsed
            if first_codename is None:
                first_codename = parsed
        if first_codename is not None:
            return first_codename
    norm_cwd = normalize_pane_cwd(cwd)
    if norm_cwd:
        path_match = _WORKTREES_PATH_RE.search(norm_cwd)
        if path_match:
            return path_match.group(1)
    return None


def infer_machine_tag(
    *,
    tab_title: str = "",
    user_vars: Mapping[str, Any] | None = None,
) -> str | None:
    """Best-effort machine tag extraction from user vars or tab title prefix."""
    if isinstance(user_vars, Mapping):
        raw = user_vars.get("WT_MACHINE")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    text = tab_title or ""
    inline = _INLINE_MACHINE_TAG_RE.search(text)
    if inline:
        return inline.group(1)
    match = _MACHINE_TAG_RE.match(text)
    if match:
        return match.group(1)
    return None


@dataclass(frozen=True)
class TerminalPane:
    """Normalized view of one live terminal pane."""

    pane_id: int
    tab_id: int | None
    window_id: int | None
    title: str
    tab_title: str
    cwd: str
    is_active: bool
    workspace: str
    worktree_id: str | None = None
    machine: str | None = None
    origin_env_id: str | None = None
    worktree_from_tab_title: bool = False
    machine_from_tab_title: bool = False
    is_focused: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "pane_id": self.pane_id,
            "tab_id": self.tab_id,
            "window_id": self.window_id,
            "title": self.title,
            "tab_title": self.tab_title,
            "cwd": self.cwd,
            "is_active": self.is_active,
            "workspace": self.workspace,
            "worktree_id": self.worktree_id,
            "machine": self.machine,
        }
        if self.origin_env_id is not None:
            data["origin_env_id"] = self.origin_env_id
        if self.is_focused is not None:
            data["is_focused"] = self.is_focused
        return data


class TerminalBackend(Protocol):
    """Pluggable terminal backend interface (WezTerm CLI, Tauri/xterm.js, etc.)."""

    @property
    def name(self) -> str: ...

    def is_available(self) -> bool: ...

    def executable_path(self) -> str | None: ...

    def incarnation(self) -> str | None: ...

    def list_panes(self, *, timeout_s: float | None = None) -> list[TerminalPane]: ...

    def open_pane(
        self,
        *,
        argv: Sequence[str] | None = None,
        cwd: str | None = None,
        window_id: int | None = None,
        new_window: bool = False,
        workspace: str | None = None,
        tab_title: str | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]: ...

    def focus_pane(self, pane_id: int, *, expected_incarnation: str | None = None) -> None: ...

    def close_pane(
        self,
        pane_id: int,
        *,
        timeout_s: float | None = None,
        expected_incarnation: str | None = None,
    ) -> None: ...

    def set_tab_title(
        self,
        pane_id: int,
        title: str,
        *,
        expected_incarnation: str | None = None,
    ) -> None: ...


def discover_wezterm_binary(
    override: str | None = None,
    *,
    which: Callable[[str], str | None] = shutil.which,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Locate the ``wezterm`` CLI executable without mutating host state."""
    env_map = os.environ if env is None else env
    explicit = (override if override is not None else env_map.get(ENV_WEZTERM_BIN, "")).strip()
    if explicit:
        path = Path(explicit)
        if path.is_file():
            return str(path)
        if "/" in explicit or "\\" in explicit or os.sep in explicit:
            return None
        found = which(explicit)
        return found if found else None

    for candidate in ("wezterm", "wezterm.exe"):
        found = which(candidate)
        if found:
            return found

    standard_paths: list[Path] = []
    if os.name == "nt":
        for var, sub in (
            ("ProgramFiles", ("WezTerm", "wezterm.exe")),
            ("LOCALAPPDATA", ("Programs", "WezTerm", "wezterm.exe")),
        ):
            base = env_map.get(var, "").strip()
            if base:
                standard_paths.append(Path(base).joinpath(*sub))
    else:
        standard_paths.append(Path("/Applications/WezTerm.app/Contents/MacOS/wezterm"))
    for path in standard_paths:
        if path.is_file():
            return str(path)
    return None


def _opt_int(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


class WezTermCliBackend:
    """Headless :class:`TerminalBackend` wrapping ``wezterm cli``."""

    def __init__(
        self,
        *,
        executable: str | None = None,
        timeout_s: float = DEFAULT_COMMAND_TIMEOUT_S,
        runner: SubprocessRunner = subprocess.run,
        strip_pane_hint: bool = True,
        gui_spawner: Callable[..., Any] | None = None,
        pid_alive: Callable[[int], bool | None] | None = None,
    ) -> None:
        self._executable = executable
        self._timeout_s = max(0.5, float(timeout_s))
        self._runner = runner
        self._strip_pane_hint = bool(strip_pane_hint)
        self._gui_spawner = gui_spawner
        self._pid_alive: Callable[[int], bool | None] | None = (
            pid_alive
            if pid_alive is not None
            else (_wez_launch.is_pid_alive if runner is subprocess.run else None)
        )
        self._preferred_gui_socket: Path | None = None
        self._dead_sockets: set[str] = set()

    @property
    def name(self) -> str:
        return "wezterm"

    def executable_path(self) -> str | None:
        return discover_wezterm_binary(self._executable)

    def is_available(self) -> bool:
        return self.executable_path() is not None

    def supported_ops(self) -> frozenset[str]:
        return frozenset({"capabilities", "list", "open", "focus", "close", "set_title"})

    @staticmethod
    def _is_candidate_socket(path: Path) -> bool:
        name = path.name
        if name.endswith((".txt", ".log")):
            return False
        if not name.startswith(("gui-sock-", "wezterm-mux-")):
            return False
        try:
            st = path.stat()
        except OSError:
            return False
        import stat as _stat

        if os.name != "nt":
            return _stat.S_ISSOCK(st.st_mode)
        return not _stat.S_ISDIR(st.st_mode)

    def _discover_candidate_sockets(self) -> list[Path]:
        candidate_dirs: list[Path] = []
        xdg = os.environ.get("XDG_RUNTIME_DIR", "").strip()
        if xdg:
            candidate_dirs.append(Path(xdg) / "wezterm")
        candidate_dirs.append(Path.home() / ".local" / "share" / "wezterm")
        for directory in candidate_dirs:
            try:
                if not directory.is_dir():
                    continue
                socks = sorted(
                    p for p in directory.iterdir()
                    if self._is_candidate_socket(p)
                )
            except OSError:
                continue
            live = [p for p in socks if self._socket_key(p) not in self._dead_sockets]
            if live:
                return live
        return []

    def _discover_live_sockets(self) -> tuple[list[Path], bool]:
        return _wez_launch.discover_live_sockets(self)

    @staticmethod
    def _socket_key(sock_path: Path) -> str | None:
        try:
            resolved = str(sock_path.resolve())
            st = sock_path.stat()
            return f"wezterm:sock:{resolved}:{st.st_ino}:{st.st_ctime_ns}"
        except OSError:
            return None

    def _select_socket(self) -> tuple[Path | None, str | None, bool]:
        """Resolve the active WezTerm socket, refreshing stale ``WEZTERM_UNIX_SOCKET`` hints.

        Returns ``(socket_path, incarnation_id, env_was_stale)``.
        """
        sock_env = os.environ.get("WEZTERM_UNIX_SOCKET", "").strip()
        env_stale = False
        if sock_env:
            env_path = Path(sock_env)
            env_key = self._socket_key(env_path)
            if env_key is not None and env_key not in self._dead_sockets:
                return env_path, env_key, False
            env_stale = True
        candidates = self._discover_candidate_sockets()
        if self._preferred_gui_socket is not None:
            pref_key = self._socket_key(self._preferred_gui_socket)
            if pref_key is not None and pref_key not in self._dead_sockets:
                for cand in candidates:
                    if self._socket_key(cand) == pref_key:
                        return cand, pref_key, env_stale
            self._preferred_gui_socket = None
        if len(candidates) == 1:
            key = self._socket_key(candidates[0])
            if key is not None:
                return candidates[0], key, env_stale
        gui_candidates = [c for c in candidates if self._is_gui_socket(c)]
        if len(gui_candidates) == 1:
            key = self._socket_key(gui_candidates[0])
            if key is not None:
                return gui_candidates[0], key, env_stale
        return None, None, env_stale

    def _build_subprocess_env(self) -> tuple[dict[str, str] | None, str | None]:
        sock_path, sock_key, env_stale = self._select_socket()
        if sock_path is not None:
            env = dict(os.environ)
            env["WEZTERM_UNIX_SOCKET"] = str(sock_path.resolve())
            return env, sock_key
        if env_stale:
            env = dict(os.environ)
            env.pop("WEZTERM_UNIX_SOCKET", None)
            return env, None
        return None, None

    def incarnation(self) -> str | None:
        """Identify the active WezTerm mux socket incarnation; return ``None`` if unobservable."""
        _, sock_key, _ = self._select_socket()
        return sock_key

    def _invoke_cli_once(
        self,
        argv: list[str],
        *,
        effective_timeout: float,
        env: dict[str, str] | None,
    ) -> subprocess.CompletedProcess[str]:
        effective_env = env
        source_env = effective_env if effective_env is not None else os.environ
        strip_keys: tuple[str, ...] = (
            ("WEZTERM_PANE", *_NESTED_MUX_ENV_VARS)
            if self._strip_pane_hint
            else _NESTED_MUX_ENV_VARS
        )
        if any(k in source_env for k in strip_keys):
            cleaned = dict(source_env)
            for k in strip_keys:
                cleaned.pop(k, None)
            effective_env = cleaned
        run_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": effective_timeout,
            **no_window_kwargs(),
        }
        if effective_env is not None:
            run_kwargs["env"] = effective_env
        try:
            return self._runner(argv, **run_kwargs)
        except subprocess.TimeoutExpired as exc:
            raise TerminalControlError(
                f"wezterm cli timed out after {effective_timeout:.1f}s",
                code="timeout",
            ) from exc
        except OSError as exc:
            raise TerminalControlError(
                f"wezterm cli could not be launched: {exc}",
                code="backend-unavailable",
            ) from exc

    @staticmethod
    def _is_pre_connect_refusal(detail: str) -> bool:
        """True only when socket connect itself failed pre-RPC (never pipe or spawn ENOENT errors)."""
        lower = detail.lower()
        if "broken pipe" in lower or "pipe is being closed" in lower or re.search(r"\bos error 232\b", lower):
            return False
        if any(
            marker in lower
            for marker in (
                "connection refused",
                "failed to connect",
                "unable to connect",
            )
        ):
            return True
        if re.search(r"\bos error 111\b", lower):
            return True
        # Missing-file errors only count as pre-connect socket refusal when the diagnostic
        # explicitly names a socket/connect target (not a missing spawn executable or --cwd).
        if ("socket" in lower or "connect" in lower) and (
            "no such file or directory" in lower
            or "cannot find the file" in lower
            or re.search(r"\bos error 2\b", lower) is not None
        ):
            return True
        return False

    @classmethod
    def _is_tab_spawn_connect_refusal(cls, exc: TerminalControlError) -> bool:
        detail = str(exc)
        return (
            exc.code == "command-failed"
            and "failed to connect to socket" in detail.lower()
            and cls._is_pre_connect_refusal(detail)
        )

    @staticmethod
    def _is_socket_connection_error(detail: str) -> bool:
        lower = detail.lower()
        return WezTermCliBackend._is_pre_connect_refusal(lower) or any(
            marker in lower
            for marker in (
                "connect to",
                "broken pipe",
            )
        )

    def _run_cli_with_incarnation(
        self,
        subargs: Sequence[str],
        *,
        no_auto_start: bool = True,
        timeout_s: float | None = None,
        allow_socket_rediscovery: bool = True,
        pinned_env: dict[str, str] | None = None,
        use_pinned_env: bool = False,
        expected_incarnation: str | None = None,
    ) -> tuple[str, str | None]:
        binary = self.executable_path()
        if not binary:
            raise TerminalControlError(
                "wezterm CLI executable not found on PATH or standard install locations",
                code="backend-unavailable",
            )
        effective_timeout = self._timeout_s if timeout_s is None else max(0.05, float(timeout_s))
        call_deadline = time.monotonic() + effective_timeout
        prefix = [binary, "cli", "--no-auto-start"] if no_auto_start else [binary, "cli"]
        argv = [*prefix, *subargs]
        if expected_incarnation is not None:
            sock_path, current_inc, _ = self._select_socket()
            if sock_path is None or current_inc != expected_incarnation:
                raise TerminalControlError(
                    "terminal mux changed or disappeared after target lookup; inspect terminal.list and retry",
                    code="unavailable",
                    obsolete=(current_inc is not None and current_inc != expected_incarnation),
                )
            env_bound = dict(os.environ)
            env_bound["WEZTERM_UNIX_SOCKET"] = str(sock_path.resolve())
            child_env: dict[str, str] | None = env_bound
            active_key: str | None = expected_incarnation
            serving_inc: str | None = expected_incarnation
        elif use_pinned_env:
            child_env, active_key, serving_inc = pinned_env, None, None
        else:
            child_env, active_key = self._build_subprocess_env()
            serving_inc = active_key
        proc = self._invoke_cli_once(argv, effective_timeout=effective_timeout, env=child_env)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            if (
                active_key is not None
                and expected_incarnation is None
                and self._is_socket_connection_error(detail)
            ):
                # Inherited WEZTERM_UNIX_SOCKET or a discovered leftover gui-sock-*
                # points at a dead socket left behind after a GUI/mux exited.
                # Only retry on a newly discovered mux when read-only and budget remains.
                self._dead_sockets.add(active_key)
                if allow_socket_rediscovery:
                    retry_timeout = call_deadline - time.monotonic()
                    retry_env, retry_key = self._build_subprocess_env()
                    if (
                        retry_key is not None
                        and retry_key != active_key
                        and retry_env is not None
                        and retry_timeout >= 0.05
                    ):
                        try:
                            proc = self._invoke_cli_once(argv, effective_timeout=retry_timeout, env=retry_env)
                        except TerminalControlError:
                            self._dead_sockets.discard(active_key)
                            raise
                        serving_inc = retry_key
                        if proc.returncode != 0:
                            self._dead_sockets.discard(active_key)
                    else:
                        self._dead_sockets.discard(active_key)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            snippet = detail[:400] if detail else f"exit code {proc.returncode}"
            raise TerminalControlError(
                f"wezterm cli failed: {snippet}",
                code="command-failed",
            )
        return proc.stdout or "", serving_inc

    def _run_cli(
        self,
        subargs: Sequence[str],
        *,
        no_auto_start: bool = True,
        timeout_s: float | None = None,
        allow_socket_rediscovery: bool = True,
        pinned_env: dict[str, str] | None = None,
        use_pinned_env: bool = False,
        expected_incarnation: str | None = None,
    ) -> str:
        out, _ = self._run_cli_with_incarnation(
            subargs,
            no_auto_start=no_auto_start,
            timeout_s=timeout_s,
            allow_socket_rediscovery=allow_socket_rediscovery,
            pinned_env=pinned_env,
            use_pinned_env=use_pinned_env,
            expected_incarnation=expected_incarnation,
        )
        return out

    def _list_panes_raw(
        self,
        *,
        timeout_s: float | None = None,
        allow_socket_rediscovery: bool = True,
        pinned_env: dict[str, str] | None = None,
        use_pinned_env: bool = False,
    ) -> tuple[list[TerminalPane], str | None]:
        budget = self._timeout_s if timeout_s is None else max(0.05, float(timeout_s))
        list_deadline = time.monotonic() + budget
        effective_pinned_env = pinned_env
        effective_use_pinned = use_pinned_env
        resolved_inc: str | None = None
        prefetched_raw: str | None = None
        if not use_pinned_env and not os.environ.get("WEZTERM_UNIX_SOCKET", "").strip():
            eff_env, eff_use, resolved_inc, prefetched_raw = _wez_launch.resolve_list_socket_env(
                self, deadline=list_deadline, allow_socket_rediscovery=allow_socket_rediscovery,
            )
            if eff_use:
                effective_pinned_env = eff_env
                effective_use_pinned = True
        if prefetched_raw is not None:
            raw_out = prefetched_raw
            serving_inc = resolved_inc
        else:
            raw_out, serving_inc = self._run_cli_with_incarnation(
                ["list", "--format", "json"],
                no_auto_start=True,
                timeout_s=max(0.05, list_deadline - time.monotonic()),
                allow_socket_rediscovery=allow_socket_rediscovery,
                pinned_env=effective_pinned_env,
                use_pinned_env=effective_use_pinned,
            )
            if serving_inc is None and resolved_inc is not None:
                serving_inc = resolved_inc
        try:
            parsed = json.loads(raw_out) if raw_out.strip() else []
        except ValueError as exc:
            raise TerminalControlError(
                f"wezterm cli list returned invalid JSON: {exc}",
                code="command-failed",
            ) from exc
        if not isinstance(parsed, list):
            raise TerminalControlError(
                "wezterm cli list returned a non-list payload",
                code="command-failed",
            )
        panes: list[TerminalPane] = []
        for item in parsed:
            if not isinstance(item, dict):
                continue
            pane_id = _opt_int(item.get("pane_id"))
            if pane_id is None:
                continue
            title = str(item.get("title") or "")
            tab_title = str(item.get("tab_title") or "")
            cwd = normalize_pane_cwd(str(item.get("cwd") or ""))
            user_vars = item.get("user_vars") if isinstance(item.get("user_vars"), Mapping) else None
            uv_wt = infer_worktree_id(user_vars=user_vars)
            tab_wt = infer_worktree_id(tab_title=tab_title)
            inferred_wt = infer_worktree_id(
                tab_title=tab_title, title=title, cwd=cwd, user_vars=user_vars,
            )
            uv_machine = infer_machine_tag(user_vars=user_vars)
            inferred_machine = infer_machine_tag(tab_title=tab_title, user_vars=user_vars)
            panes.append(
                TerminalPane(
                    pane_id=pane_id,
                    tab_id=_opt_int(item.get("tab_id")),
                    window_id=_opt_int(item.get("window_id")),
                    title=title,
                    tab_title=tab_title,
                    cwd=cwd,
                    is_active=bool(item.get("is_active", False)),
                    workspace=str(item.get("workspace") or ""),
                    worktree_id=inferred_wt,
                    machine=inferred_machine,
                    worktree_from_tab_title=(
                        uv_wt is None and tab_wt is not None and inferred_wt == tab_wt
                    ),
                    machine_from_tab_title=(uv_machine is None and inferred_machine is not None),
                )
            )
        panes.sort(key=lambda p: (p.window_id or 0, p.tab_id or 0, p.pane_id))
        return panes, serving_inc

    def focused_pane_ids(
        self, *, expected_incarnation: str | None = None, timeout_s: float | None = None,
    ) -> set[int] | None:
        return _wez_launch.resolve_focused_pane_ids(
            self, expected_incarnation=expected_incarnation, timeout_s=timeout_s,
        )

    def list_panes_with_incarnation(
        self, *, timeout_s: float | None = None,
    ) -> tuple[list[TerminalPane], str | None]:
        """List panes together with the exact mux incarnation that served the listing."""
        return self._list_panes_raw(timeout_s=timeout_s)

    def list_panes(self, *, timeout_s: float | None = None) -> list[TerminalPane]:
        panes, _ = self._list_panes_raw(timeout_s=timeout_s)
        return panes

    @staticmethod
    def _is_gui_socket(sock_path: Path | None) -> bool:
        return _wez_launch.is_gui_socket(sock_path)

    def _discover_gui_binary(self) -> str | None:
        return _wez_launch.discover_gui_binary(self)

    def _probe_existing_gui_sockets(self, *, deadline: float) -> tuple[Path, str] | None:
        return _wez_launch.probe_existing_gui_sockets(self, deadline=deadline)

    def _cold_launch_gui(self, *, deadline: float) -> tuple[Path, str] | None:
        return _wez_launch.cold_launch_gui(self, deadline=deadline)

    def _spawn_into_cold_gui(
        self,
        *,
        subargs: list[str],
        deadline: float,
    ) -> tuple[str, str, dict[str, str]] | None:
        return _wez_launch.spawn_into_cold_gui(self, subargs=subargs, deadline=deadline)

    def open_pane(
        self,
        *,
        argv: Sequence[str] | None = None,
        cwd: str | None = None,
        window_id: int | None = None,
        new_window: bool = False,
        workspace: str | None = None,
        tab_title: str | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        budget = self._timeout_s if timeout_s is None else max(0.2, float(timeout_s))
        deadline = time.monotonic() + budget
        subargs: list[str] = ["spawn"]
        cold_gui_subargs: list[str] = ["spawn"]
        if new_window:
            subargs.append("--new-window")
            if workspace:
                subargs.extend(["--workspace", workspace])
                cold_gui_subargs.extend(["--new-window", "--workspace", workspace])
        elif window_id is not None:
            subargs.extend(["--window-id", str(window_id)])
            cold_gui_subargs.extend(["--window-id", str(window_id)])
        if cwd:
            subargs.extend(["--cwd", cwd])
            cold_gui_subargs.extend(["--cwd", cwd])
        if argv:
            subargs.append("--")
            subargs.extend(argv)
            cold_gui_subargs.append("--")
            cold_gui_subargs.extend(argv)

        # Pin spawn, post-spawn set-tab-title, post-spawn list lookup, and receipt
        # incarnation to one mux socket so pane IDs never leak across mux restarts.
        sock_path, creating_inc, env_stale = self._select_socket()
        pinned_env: dict[str, str] | None = None
        if sock_path is not None:
            pinned_env = dict(os.environ)
            pinned_env["WEZTERM_UNIX_SOCKET"] = str(sock_path.resolve())
        elif env_stale:
            pinned_env = dict(os.environ)
            pinned_env.pop("WEZTERM_UNIX_SOCKET", None)

        can_cold_launch_gui = (
            new_window
            and window_id is None
            and not os.environ.get("WEZTERM_UNIX_SOCKET", "").strip()
        )
        has_gui_cold_launch = self._gui_spawner is not None or self._runner is subprocess.run
        raw_out: str | None = None
        if can_cold_launch_gui:
            pruned_open, _ = self._discover_live_sockets()
            if sock_path is not None and self._socket_key(sock_path) in self._dead_sockets:
                sock_path, creating_inc, pinned_env = None, None, None
            if not self._is_gui_socket(sock_path):
                gui_cands = [c for c in pruned_open if self._is_gui_socket(c)]
                if len(gui_cands) >= 2:
                    reused_gui = self._probe_existing_gui_sockets(deadline=deadline)
                    if reused_gui is not None:
                        sock_path, creating_inc = reused_gui
                        pinned_env = dict(os.environ)
                        pinned_env["WEZTERM_UNIX_SOCKET"] = str(sock_path.resolve())
                elif len(gui_cands) == 1:
                    sock_path = gui_cands[0]
                    creating_inc = self._socket_key(sock_path)
                    pinned_env = dict(os.environ)
                    pinned_env["WEZTERM_UNIX_SOCKET"] = str(sock_path.resolve())
                if not self._is_gui_socket(sock_path):
                    cold_result = self._spawn_into_cold_gui(subargs=cold_gui_subargs, deadline=deadline)
                    if cold_result is not None:
                        raw_out, creating_inc, pinned_env = cold_result

        if raw_out is None:
            # Opening a tab must not daemonize a headless mux if its endpoint disappeared.
            use_no_auto_start = not new_window or (
                can_cold_launch_gui and self._is_gui_socket(sock_path) and has_gui_cold_launch
            )
            try:
                raw_out = self._run_cli(
                    subargs,
                    no_auto_start=use_no_auto_start,
                    timeout_s=max(0.1, deadline - time.monotonic()),
                    allow_socket_rediscovery=False,
                    pinned_env=pinned_env,
                    use_pinned_env=True,
                ).strip()
            except TerminalControlError as exc:
                # Only retry an auto-discovered leftover gui-sock-* that refused connection
                # pre-RPC (never on broken pipe, caller-pinned WEZTERM_UNIX_SOCKET, or
                # window_id-targeted spawns where switching mux could duplicate/misroute).
                if (
                    creating_inc is None
                    or window_id is not None
                    or os.environ.get("WEZTERM_UNIX_SOCKET", "").strip()
                    or exc.code != "command-failed"
                    or not self._is_pre_connect_refusal(str(exc))
                ):
                    if not new_window and self._is_tab_spawn_connect_refusal(exc):
                        raise TerminalControlError(str(exc), code="backend-unavailable") from exc
                    raise
                failed_inc = creating_inc
                self._dead_sockets.add(failed_inc)
                retry_timeout = deadline - time.monotonic()
                if retry_timeout < 0.05:
                    self._dead_sockets.discard(failed_inc)
                    if not new_window and self._is_tab_spawn_connect_refusal(exc):
                        raise TerminalControlError(str(exc), code="backend-unavailable") from exc
                    raise
                retry_sock, retry_inc, _ = self._select_socket()
                if can_cold_launch_gui:
                    rem_live, _ = self._discover_live_sockets()
                    rem_guis = [c for c in rem_live if self._is_gui_socket(c)]
                    if rem_guis:
                        try:
                            reused_retry = self._probe_existing_gui_sockets(deadline=deadline)
                        except TerminalControlError:
                            self._dead_sockets.discard(failed_inc)
                            raise
                        if reused_retry is not None:
                            retry_sock, retry_inc = reused_retry
                        else:
                            retry_sock, retry_inc = None, None
                    if not self._is_gui_socket(retry_sock):
                        try:
                            cold_result = self._spawn_into_cold_gui(subargs=cold_gui_subargs, deadline=deadline)
                        except TerminalControlError:
                            self._dead_sockets.discard(failed_inc)
                            raise
                        if cold_result is not None:
                            raw_out, creating_inc, pinned_env = cold_result
                if raw_out is None:
                    retry_env = dict(os.environ)
                    if retry_sock is not None:
                        retry_env["WEZTERM_UNIX_SOCKET"] = str(retry_sock.resolve())
                    else:
                        retry_env.pop("WEZTERM_UNIX_SOCKET", None)
                    retry_no_auto = not new_window or (
                        can_cold_launch_gui and self._is_gui_socket(retry_sock) and has_gui_cold_launch
                    )
                    try:
                        raw_out = self._run_cli(
                            subargs,
                            no_auto_start=retry_no_auto,
                            timeout_s=max(0.05, deadline - time.monotonic()),
                            allow_socket_rediscovery=False,
                            pinned_env=retry_env,
                            use_pinned_env=True,
                        ).strip()
                    except TerminalControlError as retry_exc:
                        self._dead_sockets.discard(failed_inc)
                        if (
                            not new_window
                            and self._is_tab_spawn_connect_refusal(exc)
                            and self._is_tab_spawn_connect_refusal(retry_exc)
                        ):
                            raise TerminalControlError(str(retry_exc), code="backend-unavailable") from retry_exc
                        raise
                    # If the unpinned retry succeeded with no replacement socket observable,
                    # the original socket may have recovered transiently; clear its exclusion
                    # while keeping this spawn receipt safely unpinned.
                    if retry_inc is None and not self._discover_candidate_sockets():
                        self._dead_sockets.discard(failed_inc)
                    creating_inc = retry_inc
                    pinned_env = retry_env
        try:
            pane_id = int(raw_out.splitlines()[-1].strip())
        except (IndexError, ValueError) as exc:
            raise TerminalControlError(
                f"wezterm cli spawn did not return a pane id: {raw_out[:120]!r}",
                code="command-failed",
            ) from exc
        if pane_id < 0:
            raise TerminalControlError(
                f"wezterm cli spawn returned negative pane id {pane_id}",
                code="command-failed",
            )

        title_applied = False
        title_error: str | None = None
        if tab_title:
            if creating_inc is None:
                title_error = (
                    "creating mux identity is unpinned; skipped post-spawn title update "
                    "to avoid cross-mux pane collision"
                )
            else:
                remaining = deadline - time.monotonic()
                if remaining < _MIN_OPTIONAL_STAGE_BUDGET_S:
                    title_error = "operation budget exhausted after pane creation"
                else:
                    try:
                        self._run_cli(
                            ["set-tab-title", "--pane-id", str(pane_id), "--", tab_title],
                            no_auto_start=True,
                            timeout_s=remaining,
                            allow_socket_rediscovery=False,
                            pinned_env=pinned_env,
                            use_pinned_env=True,
                        )
                        title_applied = True
                    except TerminalControlError as exc:
                        title_error = str(exc)

        tab_id: int | None = None
        resolved_window_id: int | None = window_id
        remaining = deadline - time.monotonic()
        if creating_inc is not None and remaining >= _MIN_OPTIONAL_STAGE_BUDGET_S:
            try:
                listed, _ = self._list_panes_raw(
                    timeout_s=remaining,
                    allow_socket_rediscovery=False,
                    pinned_env=pinned_env,
                    use_pinned_env=True,
                )
                for pane in listed:
                    if pane.pane_id == pane_id:
                        tab_id = pane.tab_id
                        resolved_window_id = pane.window_id
                        break
            except TerminalControlError:
                pass

        result: dict[str, Any] = {
            "pane_id": pane_id,
            "tab_id": tab_id,
            "window_id": resolved_window_id,
            "title_applied": title_applied,
        }
        if creating_inc is not None:
            result["_incarnation"] = creating_inc
        if title_error is not None:
            result["title_error"] = title_error
        return result

    def focus_pane(self, pane_id: int, *, expected_incarnation: str | None = None) -> None:
        self._run_cli(
            ["activate-pane", "--pane-id", str(pane_id)],
            no_auto_start=True,
            allow_socket_rediscovery=False,
            expected_incarnation=expected_incarnation,
        )

    def close_pane(
        self,
        pane_id: int,
        *,
        timeout_s: float | None = None,
        expected_incarnation: str | None = None,
    ) -> None:
        self._run_cli(
            ["kill-pane", "--pane-id", str(pane_id)],
            no_auto_start=True,
            timeout_s=timeout_s,
            allow_socket_rediscovery=False,
            expected_incarnation=expected_incarnation,
        )

    def set_tab_title(
        self,
        pane_id: int,
        title: str,
        *,
        expected_incarnation: str | None = None,
        timeout_s: float | None = None,
    ) -> None:
        self._run_cli(
            ["set-tab-title", "--pane-id", str(pane_id), "--", title],
            timeout_s=timeout_s,
            no_auto_start=True,
            allow_socket_rediscovery=False,
            expected_incarnation=expected_incarnation,
        )
