"""Bidirectional Terminal Control API (``terminal-control-v1``) for ``status-monitor``.

Exposes a pluggable :class:`TerminalBackend` protocol (with a headless
:class:`WezTermCliBackend` wrapping ``wezterm cli``) over the resident
``status-monitor`` authenticated JSON-line control plane so agents,
``context-handoff``, and ``worktree-manager`` can inspect and manage live
terminal tabs/panes without terminal-specific coupling.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import unquote, urlparse

from agent_procutil import no_window_kwargs

from .handoff_prompt_receipt_control import unique_object

if TYPE_CHECKING:
    from .status_monitor_cutover import ControlServer

CONTRACT_VERSION = 1
CAPABILITY = "terminal-control-v1"
ACTION = "terminal-control"
POINT_ACTIONS = frozenset({ACTION})
ACTIONS = POINT_ACTIONS
FRAME_BYTES = 256 * 1024
DEFAULT_COMMAND_TIMEOUT_S = 5.0
MAX_ARGV_LEN = 128
MAX_TITLE_LEN = 256
ENV_WEZTERM_BIN = "AGENT_WORKTREES_WEZTERM_BIN"

SUPPORTED_OPS = frozenset({"capabilities", "list", "open", "focus", "close", "set_title"})

_WORKTREE_ID_RE = re.compile(r"\b([a-z][a-z0-9]*-[a-z][a-z0-9]*-[0-9a-f]{4})\b")
_MUX_SESSION_RE = re.compile(r"\bwt-([a-z0-9][a-z0-9._-]{2,63})\b")
_WORKTREES_PATH_RE = re.compile(
    r"(?:^|[\\/])(?:\.worktrees[\\/][^\\/]+[\\/]|[^\\/]+\.worktrees[\\/])"
    r"([a-z0-9][a-z0-9._-]{2,63})(?:[\\/]|$)",
    re.IGNORECASE,
)
_MACHINE_TAG_RE = re.compile(r"^\s*\[([A-Za-z0-9._-]{1,32})\]")

_LIST_FIELDS = frozenset({"contract_version", "op", "worktree_id", "workspace", "window_id"})
_CAPABILITIES_FIELDS = frozenset({"contract_version", "op"})
_OPEN_FIELDS = frozenset({
    "contract_version",
    "op",
    "argv",
    "cwd",
    "window_id",
    "new_window",
    "workspace",
    "tab_title",
    "worktree_id",
    "operation_key",
    "timeout_s",
})
_OPEN_RECEIPT_TTL_S = 300.0
_MAX_OPEN_RECEIPTS = 256
_MIN_OPTIONAL_STAGE_BUDGET_S = 0.15
_TARGET_FIELDS = frozenset({"contract_version", "op", "pane_id", "worktree_id"})
_SET_TITLE_FIELDS = frozenset({"contract_version", "op", "pane_id", "worktree_id", "title"})

SubprocessRunner = Callable[..., subprocess.CompletedProcess[str]]


class TerminalControlError(Exception):
    """Structured error raised by terminal-control validation or backend execution."""

    def __init__(self, message: str, *, code: str = "invalid-request") -> None:
        super().__init__(message)
        self.code = code


def error_envelope(code: str, message: str) -> dict[str, Any]:
    """Build a structured ``terminal-control-v1`` error payload."""
    return {
        "ok": False,
        "contract_version": CONTRACT_VERSION,
        "error": {"code": code, "message": message},
    }


def decode_request(raw: bytes, action: str) -> dict[str, Any]:
    """Strictly validate one authenticated JSON-line ``terminal-control`` request."""
    if action not in ACTIONS:
        raise TerminalControlError("invalid terminal-control action")
    if len(raw) > FRAME_BYTES or not raw.endswith(b"\n"):
        raise TerminalControlError("invalid terminal-control request frame")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
    except (UnicodeError, ValueError) as exc:
        raise TerminalControlError("invalid terminal-control JSON") from exc
    if (
        not isinstance(value, dict)
        or set(value) != {"version", "token", "action", "payload"}
        or type(value.get("version")) is not int
        or value["version"] != 1
        or value.get("action") != action
        or not isinstance(value.get("token"), str)
        or not value["token"]
        or not isinstance(value.get("payload"), dict)
    ):
        raise TerminalControlError("invalid terminal-control envelope")
    return value


def encode_frame(frame: dict[str, Any]) -> bytes:
    """Serialize one JSON-line terminal-control frame."""
    return json.dumps(
        frame, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
    ).encode("utf-8") + b"\n"


def encode_result(result: dict[str, Any]) -> bytes:
    """Serialize one JSON-line terminal-control point response."""
    return encode_frame({"version": 1, "result": result})


def normalize_pane_cwd(raw_cwd: str) -> str:
    """Normalize a terminal-reported working directory (including ``file://`` URIs)."""
    text = raw_cwd.strip()
    if not text:
        return ""
    if text.lower().startswith("file://"):
        parsed = urlparse(text)
        path = unquote(parsed.path or "")
        # Windows file://HOST/C:/dir -> C:/dir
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
        match = _WORKTREE_ID_RE.search(candidate)
        if match:
            return match.group(1)
        mux_match = _MUX_SESSION_RE.search(candidate)
        if mux_match:
            return mux_match.group(1)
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
    match = _MACHINE_TAG_RE.match(tab_title or "")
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

    def to_dict(self) -> dict[str, Any]:
        return {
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


class TerminalBackend(Protocol):
    """Pluggable terminal backend interface (WezTerm CLI, Tauri/xterm.js, etc.)."""

    @property
    def name(self) -> str: ...

    def is_available(self) -> bool: ...

    def executable_path(self) -> str | None: ...

    def list_panes(self) -> list[TerminalPane]: ...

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

    def focus_pane(self, pane_id: int) -> None: ...

    def close_pane(self, pane_id: int) -> None: ...

    def set_tab_title(self, pane_id: int, title: str) -> None: ...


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


def _require_nonneg_int(value: Any, name: str) -> int:
    if type(value) is not int or value < 0:
        raise TerminalControlError(f"invalid {name}: expected non-negative integer")
    return value


def _validate_single_line_str(value: Any, name: str, *, max_len: int = MAX_TITLE_LEN) -> str:
    if not isinstance(value, str):
        raise TerminalControlError(f"invalid {name}: expected string")
    if "\x00" in value or "\n" in value or "\r" in value:
        raise TerminalControlError(f"invalid {name}: control characters are not allowed")
    stripped = value.strip()
    if not stripped or len(stripped) > max_len:
        raise TerminalControlError(f"invalid {name}: must be 1..{max_len} characters")
    return stripped


def _validate_argv(value: Any) -> list[str]:
    if not isinstance(value, list) or not value or len(value) > MAX_ARGV_LEN:
        raise TerminalControlError(f"invalid argv: expected 1..{MAX_ARGV_LEN} string arguments")
    out: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str) or "\x00" in item:
            raise TerminalControlError("invalid argv: every element must be a string without NUL")
        if index == 0 and not item:
            raise TerminalControlError("invalid argv: executable at index 0 must be non-empty")
        out.append(item)
    return out


def _validate_timeout_s(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TerminalControlError("invalid timeout_s: expected positive number")
    out = float(value)
    if not math.isfinite(out) or out < 0.2 or out > 60.0:
        raise TerminalControlError("invalid timeout_s: must be finite between 0.2 and 60.0")
    return out


class WezTermCliBackend:
    """Headless :class:`TerminalBackend` wrapping ``wezterm cli``."""

    def __init__(
        self,
        *,
        executable: str | None = None,
        timeout_s: float = DEFAULT_COMMAND_TIMEOUT_S,
        runner: SubprocessRunner = subprocess.run,
    ) -> None:
        self._executable = executable
        self._timeout_s = max(0.5, float(timeout_s))
        self._runner = runner

    @property
    def name(self) -> str:
        return "wezterm"

    def executable_path(self) -> str | None:
        return discover_wezterm_binary(self._executable)

    def is_available(self) -> bool:
        return self.executable_path() is not None

    def _run_cli(
        self,
        subargs: Sequence[str],
        *,
        no_auto_start: bool = True,
        timeout_s: float | None = None,
    ) -> str:
        binary = self.executable_path()
        if not binary:
            raise TerminalControlError(
                "wezterm CLI executable not found on PATH or standard install locations",
                code="backend-unavailable",
            )
        effective_timeout = self._timeout_s if timeout_s is None else max(0.05, float(timeout_s))
        prefix = [binary, "cli", "--no-auto-start"] if no_auto_start else [binary, "cli"]
        argv = [*prefix, *subargs]
        try:
            proc = self._runner(
                argv,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=effective_timeout,
                **no_window_kwargs(),
            )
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
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            snippet = detail[:400] if detail else f"exit code {proc.returncode}"
            raise TerminalControlError(
                f"wezterm cli failed: {snippet}",
                code="command-failed",
            )
        return proc.stdout or ""

    def list_panes(self, *, timeout_s: float | None = None) -> list[TerminalPane]:
        raw_out = self._run_cli(["list", "--format", "json"], no_auto_start=True, timeout_s=timeout_s)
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
                    worktree_id=infer_worktree_id(
                        tab_title=tab_title, title=title, cwd=cwd, user_vars=user_vars,
                    ),
                    machine=infer_machine_tag(tab_title=tab_title, user_vars=user_vars),
                )
            )
        panes.sort(key=lambda p: (p.window_id or 0, p.tab_id or 0, p.pane_id))
        return panes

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
        if new_window:
            subargs.append("--new-window")
            if workspace:
                subargs.extend(["--workspace", workspace])
        elif window_id is not None:
            subargs.extend(["--window-id", str(window_id)])
        if cwd:
            subargs.extend(["--cwd", cwd])
        if argv:
            subargs.append("--")
            subargs.extend(argv)

        raw_out = self._run_cli(
            subargs,
            no_auto_start=False,
            timeout_s=max(0.1, deadline - time.monotonic()),
        ).strip()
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
            remaining = deadline - time.monotonic()
            if remaining < _MIN_OPTIONAL_STAGE_BUDGET_S:
                title_error = "operation budget exhausted after pane creation"
            else:
                try:
                    self._run_cli(
                        ["set-tab-title", "--pane-id", str(pane_id), "--", tab_title],
                        no_auto_start=True,
                        timeout_s=remaining,
                    )
                    title_applied = True
                except TerminalControlError as exc:
                    title_error = str(exc)

        tab_id: int | None = None
        resolved_window_id: int | None = window_id
        remaining = deadline - time.monotonic()
        if remaining >= _MIN_OPTIONAL_STAGE_BUDGET_S:
            try:
                for pane in self.list_panes(timeout_s=remaining):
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
        if title_error is not None:
            result["title_error"] = title_error
        return result

    def focus_pane(self, pane_id: int) -> None:
        self._run_cli(["activate-pane", "--pane-id", str(pane_id)], no_auto_start=True)

    def close_pane(self, pane_id: int) -> None:
        self._run_cli(["kill-pane", "--pane-id", str(pane_id)], no_auto_start=True)

    def set_tab_title(self, pane_id: int, title: str) -> None:
        self._run_cli(["set-tab-title", "--pane-id", str(pane_id), "--", title], no_auto_start=True)


class _InflightOpen:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: dict[str, Any] | None = None
        self.ok = False


class TerminalControlRuntime:
    """Resident ``terminal-control-v1`` dispatcher owned by ``WorktreesRuntime``."""

    def __init__(
        self,
        backend: TerminalBackend | None = None,
        *,
        admitted: Callable[[], bool] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._backend: TerminalBackend = backend if backend is not None else WezTermCliBackend()
        self._admitted = admitted
        self._closed: str | None = "unready"
        self._pane_worktrees: dict[int, str] = {}
        self._open_receipts: dict[str, tuple[float, dict[str, Any]]] = {}
        self._open_inflight: dict[str, _InflightOpen] = {}

    def set_backend(self, backend: TerminalBackend) -> None:
        with self._lock:
            self._backend = backend

    def activate(self) -> None:
        with self._lock:
            self._closed = None

    def close(self, reason: str = "draining") -> None:
        with self._lock:
            self._closed = reason

    def counts(self, server: ControlServer) -> dict[str, int]:
        return {ACTION: server.current_read_count(ACTION)}

    def _check_admitted(self) -> tuple[TerminalBackend, dict[str, Any] | None]:
        with self._lock:
            closed = self._closed
            backend = self._backend
            admitted = self._admitted
        if closed is not None:
            return backend, error_envelope("unavailable", f"terminal control is {closed}")
        if admitted is not None and not admitted():
            return backend, error_envelope("unavailable", "terminal control owner is superseded")
        return backend, None

    def _list_panes_with_associations(self, backend: TerminalBackend) -> list[TerminalPane]:
        panes = backend.list_panes()
        live_ids = {p.pane_id for p in panes}
        with self._lock:
            stale = [pid for pid in self._pane_worktrees if pid not in live_ids]
            for pid in stale:
                self._pane_worktrees.pop(pid, None)
            associations = dict(self._pane_worktrees)
        enriched: list[TerminalPane] = []
        for pane in panes:
            explicit_wt = associations.get(pane.pane_id)
            if explicit_wt is not None and pane.worktree_id != explicit_wt:
                enriched.append(replace(pane, worktree_id=explicit_wt))
            else:
                enriched.append(pane)
        return enriched

    def _prune_receipts_locked(self, now: float) -> None:
        expired = [key for key, (ts, _) in self._open_receipts.items() if now - ts > _OPEN_RECEIPT_TTL_S]
        for key in expired:
            self._open_receipts.pop(key, None)
        while len(self._open_receipts) > _MAX_OPEN_RECEIPTS:
            oldest = next(iter(self._open_receipts))
            self._open_receipts.pop(oldest, None)

    def _resolve_target_pane_id(
        self,
        backend: TerminalBackend,
        *,
        pane_id: Any,
        worktree_id: Any,
    ) -> tuple[int, str | None]:
        has_pane = pane_id is not None
        has_wt = worktree_id is not None
        if has_pane == has_wt:
            raise TerminalControlError("specify exactly one of pane_id or worktree_id")
        if has_pane:
            return _require_nonneg_int(pane_id, "pane_id"), None
        wt = _validate_single_line_str(worktree_id, "worktree_id", max_len=128)
        matches = [pane for pane in self._list_panes_with_associations(backend) if pane.worktree_id == wt]
        if not matches:
            raise TerminalControlError(
                f"no terminal pane found for worktree_id {wt!r}",
                code="not-found",
            )
        if len(matches) > 1:
            ids = ", ".join(str(p.pane_id) for p in matches)
            raise TerminalControlError(
                f"multiple terminal panes ({ids}) match worktree_id {wt!r}; pass pane_id explicitly",
                code="ambiguous-target",
            )
        return matches[0].pane_id, wt

    def _handle_open(self, backend: TerminalBackend, payload: dict[str, Any]) -> dict[str, Any]:
        if set(payload) - _OPEN_FIELDS:
            raise TerminalControlError("unexpected fields for open")
        argv = _validate_argv(payload["argv"]) if payload.get("argv") is not None else None
        cwd = (
            _validate_single_line_str(payload["cwd"], "cwd", max_len=1024)
            if payload.get("cwd") is not None else None
        )
        window_id = (
            _require_nonneg_int(payload["window_id"], "window_id")
            if payload.get("window_id") is not None else None
        )
        raw_new_window = payload.get("new_window", False)
        if type(raw_new_window) is not bool:
            raise TerminalControlError("invalid new_window: expected boolean")
        if raw_new_window and window_id is not None:
            raise TerminalControlError("pass either new_window or window_id, not both")
        workspace = (
            _validate_single_line_str(payload["workspace"], "workspace", max_len=128)
            if payload.get("workspace") is not None else None
        )
        if workspace is not None and not raw_new_window:
            raise TerminalControlError("workspace requires new_window=true")
        tab_title = (
            _validate_single_line_str(payload["tab_title"], "tab_title")
            if payload.get("tab_title") is not None else None
        )
        worktree_id = (
            _validate_single_line_str(payload["worktree_id"], "worktree_id", max_len=128)
            if payload.get("worktree_id") is not None else None
        )
        operation_key = (
            _validate_single_line_str(payload["operation_key"], "operation_key", max_len=128)
            if payload.get("operation_key") is not None else None
        )
        timeout_s = (
            _validate_timeout_s(payload["timeout_s"])
            if payload.get("timeout_s") is not None else None
        )
        if tab_title is None and worktree_id is not None:
            tab_title = worktree_id

        inflight: _InflightOpen | None = None
        if operation_key is not None:
            wait_target: _InflightOpen | None = None
            with self._lock:
                self._prune_receipts_locked(time.monotonic())
                cached = self._open_receipts.get(operation_key)
                if cached is not None:
                    return {**cached[1], "replayed": True}
                existing = self._open_inflight.get(operation_key)
                if existing is not None:
                    wait_target = existing
                else:
                    inflight = _InflightOpen()
                    self._open_inflight[operation_key] = inflight
            if wait_target is not None:
                wait_budget = timeout_s if timeout_s is not None else DEFAULT_COMMAND_TIMEOUT_S
                if not wait_target.done.wait(timeout=wait_budget):
                    raise TerminalControlError(
                        "concurrent open with matching operation_key timed out",
                        code="timeout",
                    )
                if wait_target.ok and wait_target.result is not None:
                    return {**wait_target.result, "replayed": True}
                if wait_target.result is not None:
                    return dict(wait_target.result)
                raise TerminalControlError("concurrent open failed", code="command-failed")

        try:
            _, gate_err = self._check_admitted()
            if gate_err is not None:
                if inflight is not None:
                    inflight.result = gate_err
                return gate_err
            opened = backend.open_pane(
                argv=argv,
                cwd=cwd,
                window_id=window_id,
                new_window=raw_new_window,
                workspace=workspace,
                tab_title=tab_title,
                timeout_s=timeout_s,
            )
            pane_id = _opt_int(opened.get("pane_id"))
            if worktree_id is not None and pane_id is not None:
                with self._lock:
                    self._pane_worktrees[pane_id] = worktree_id
            result: dict[str, Any] = {
                "ok": True,
                "contract_version": CONTRACT_VERSION,
                "backend": backend.name,
                **opened,
                **({"worktree_id": worktree_id} if worktree_id is not None else {}),
                **({"operation_key": operation_key, "replayed": False} if operation_key is not None else {}),
            }
            if inflight is not None and operation_key is not None:
                with self._lock:
                    self._prune_receipts_locked(time.monotonic())
                    self._open_receipts[operation_key] = (time.monotonic(), dict(result))
                inflight.result = result
                inflight.ok = True
            return result
        except TerminalControlError as exc:
            err = error_envelope(exc.code, str(exc))
            if inflight is not None:
                inflight.result = err
            return err
        finally:
            if inflight is not None and operation_key is not None:
                with self._lock:
                    if self._open_inflight.get(operation_key) is inflight:
                        self._open_inflight.pop(operation_key, None)
                inflight.done.set()

    def handle(self, payload: dict[str, Any]) -> dict[str, Any]:
        backend, gate_err = self._check_admitted()
        if gate_err is not None:
            return gate_err

        try:
            cv = payload.get("contract_version", CONTRACT_VERSION)
            if type(cv) is not int or cv != CONTRACT_VERSION:
                raise TerminalControlError("unsupported terminal-control contract_version")
            op = payload.get("op")
            if not isinstance(op, str) or op not in SUPPORTED_OPS:
                raise TerminalControlError(f"unsupported terminal-control op: {op!r}")

            if op == "capabilities":
                if set(payload) - _CAPABILITIES_FIELDS:
                    raise TerminalControlError("unexpected fields for capabilities")
                return {
                    "ok": True,
                    "contract_version": CONTRACT_VERSION,
                    "capability": CAPABILITY,
                    "backend": backend.name,
                    "available": backend.is_available(),
                    "executable": backend.executable_path(),
                    "ops": sorted(SUPPORTED_OPS),
                }

            if op == "list":
                if set(payload) - _LIST_FIELDS:
                    raise TerminalControlError("unexpected fields for list")
                wt_filter = (
                    _validate_single_line_str(payload["worktree_id"], "worktree_id", max_len=128)
                    if payload.get("worktree_id") is not None else None
                )
                ws_filter = (
                    _validate_single_line_str(payload["workspace"], "workspace", max_len=128)
                    if payload.get("workspace") is not None else None
                )
                win_filter = (
                    _require_nonneg_int(payload["window_id"], "window_id")
                    if payload.get("window_id") is not None else None
                )
                panes = self._list_panes_with_associations(backend)
                if wt_filter is not None:
                    panes = [p for p in panes if p.worktree_id == wt_filter]
                if ws_filter is not None:
                    panes = [p for p in panes if p.workspace == ws_filter]
                if win_filter is not None:
                    panes = [p for p in panes if p.window_id == win_filter]
                return {
                    "ok": True,
                    "contract_version": CONTRACT_VERSION,
                    "backend": backend.name,
                    "panes": [p.to_dict() for p in panes],
                }

            if op == "open":
                return self._handle_open(backend, payload)

            if op == "focus":
                if set(payload) - _TARGET_FIELDS:
                    raise TerminalControlError("unexpected fields for focus")
                pane_id, resolved_wt = self._resolve_target_pane_id(
                    backend, pane_id=payload.get("pane_id"), worktree_id=payload.get("worktree_id"),
                )
                _, recheck_err = self._check_admitted()
                if recheck_err is not None:
                    return recheck_err
                backend.focus_pane(pane_id)
                return {
                    "ok": True,
                    "contract_version": CONTRACT_VERSION,
                    "backend": backend.name,
                    "pane_id": pane_id,
                    "worktree_id": resolved_wt,
                }

            if op == "close":
                if set(payload) - _TARGET_FIELDS:
                    raise TerminalControlError("unexpected fields for close")
                pane_id, resolved_wt = self._resolve_target_pane_id(
                    backend, pane_id=payload.get("pane_id"), worktree_id=payload.get("worktree_id"),
                )
                _, recheck_err = self._check_admitted()
                if recheck_err is not None:
                    return recheck_err
                backend.close_pane(pane_id)
                with self._lock:
                    self._pane_worktrees.pop(pane_id, None)
                return {
                    "ok": True,
                    "contract_version": CONTRACT_VERSION,
                    "backend": backend.name,
                    "pane_id": pane_id,
                    "worktree_id": resolved_wt,
                }

            if set(payload) - _SET_TITLE_FIELDS:
                raise TerminalControlError("unexpected fields for set_title")
            title = _validate_single_line_str(payload.get("title"), "title")
            pane_id, resolved_wt = self._resolve_target_pane_id(
                backend, pane_id=payload.get("pane_id"), worktree_id=payload.get("worktree_id"),
            )
            _, recheck_err = self._check_admitted()
            if recheck_err is not None:
                return recheck_err
            backend.set_tab_title(pane_id, title)
            return {
                "ok": True,
                "contract_version": CONTRACT_VERSION,
                "backend": backend.name,
                "pane_id": pane_id,
                "worktree_id": resolved_wt,
                "title": title,
            }
        except TerminalControlError as exc:
            return error_envelope(exc.code, str(exc))


def call_terminal_control(
    payload: dict[str, Any],
    *,
    runtime_home: Path | None = None,
    timeout: float = DEFAULT_COMMAND_TIMEOUT_S,
) -> dict[str, Any]:
    """Send one ``terminal-control`` request to the local resident ``status-monitor``."""
    from zdd import routing

    from . import status_monitor_cutover, status_monitor_runtime

    root = runtime_home if runtime_home is not None else status_monitor_runtime._aw_runtime_home()
    endpoint = routing.read_active_endpoint(root / "status-monitor-routing")
    if endpoint is None:
        return error_envelope("monitor-unavailable", "resident status-monitor is not running")
    if endpoint.client_host not in {"127.0.0.1", "::1"}:
        return error_envelope("monitor-unavailable", "resident route is not loopback")
    token = status_monitor_cutover.read_control_token(root)
    if not token:
        return error_envelope("monitor-unavailable", "resident status-monitor token is unavailable")

    effective_timeout = max(0.5, float(timeout))
    wire_payload: dict[str, Any] = {"contract_version": CONTRACT_VERSION, **payload}
    if wire_payload.get("op") == "open" and "timeout_s" not in wire_payload:
        wire_payload["timeout_s"] = round(max(0.2, min(effective_timeout * 0.85, effective_timeout - 0.2)), 3)

    deadline = time.monotonic() + effective_timeout
    request_bytes = encode_frame({
        "version": 1,
        "token": token,
        "action": ACTION,
        "payload": wire_payload,
    })
    try:
        with socket.create_connection(
            (endpoint.client_host, endpoint.port),
            timeout=min(timeout, 1.0),
        ) as sock:
            sock.settimeout(max(0.1, deadline - time.monotonic()))
            sock.sendall(request_bytes)
            chunks: list[bytes] = []
            total = 0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return error_envelope("timeout", "status-monitor terminal-control response timed out")
                sock.settimeout(remaining)
                chunk = sock.recv(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > FRAME_BYTES:
                    return error_envelope("invalid-response", "terminal-control response exceeded frame bound")
                chunks.append(chunk)
                if b"\n" in chunk:
                    break
    except TimeoutError:
        return error_envelope("timeout", "status-monitor terminal-control request timed out")
    except OSError as exc:
        return error_envelope("monitor-unavailable", f"status-monitor connection failed: {exc}")

    raw = b"".join(chunks).partition(b"\n")[0]
    if not raw.strip():
        return error_envelope("invalid-response", "empty response from status-monitor")
    try:
        decoded = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError) as exc:
        return error_envelope("invalid-response", f"invalid JSON from status-monitor: {exc}")
    result = decoded.get("result") if isinstance(decoded, dict) else None
    if not isinstance(result, dict):
        return error_envelope("invalid-response", "status-monitor response missing result object")
    return result
