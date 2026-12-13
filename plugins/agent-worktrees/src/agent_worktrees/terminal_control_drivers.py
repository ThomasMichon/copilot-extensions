"""Pluggable terminal driver registry and non-WezTerm backends for ``terminal-control-v1``.

Supports multiple terminal emulators without making WezTerm a required dependency:

- ``wezterm``: full read/write via ``wezterm cli`` (:class:`WezTermCliBackend`)
- ``konsole``: KDE Konsole via D-Bus (``qdbus``) + ``konsole --new-tab``
- ``tabby``: Tabby CLI (``tabby run`` / ``tabby open``; open-only out of the box)
- ``wt``: Windows Terminal (``wt.exe new-tab``; open-only — WT has no readback API)
- ``none``: headless/SSH-only fallback (``capabilities`` only, ``available=False``)
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from agent_procutil import no_window_kwargs

from .terminal_control_wezterm import (
    DEFAULT_COMMAND_TIMEOUT_S,
    SubprocessRunner,
    TerminalBackend,
    TerminalControlError,
    TerminalPane,
    WezTermCliBackend,
    infer_machine_tag,
    infer_worktree_id,
)

ENV_TERMINAL_DRIVER = "AGENT_WORKTREES_TERMINAL_DRIVER"
ENV_WT_BIN = "AGENT_WORKTREES_WT_BIN"
ENV_TABBY_BIN = "AGENT_WORKTREES_TABBY_BIN"
ENV_KONSOLE_BIN = "AGENT_WORKTREES_KONSOLE_BIN"
ENV_QDBUS_BIN = "AGENT_WORKTREES_QDBUS_BIN"

DRIVER_NAMES = ("wezterm", "konsole", "tabby", "wt", "none")

FULL_OPS = frozenset({"capabilities", "list", "open", "focus", "close", "set_title"})
OPEN_ONLY_OPS = frozenset({"capabilities", "open"})
CAPABILITIES_ONLY_OPS = frozenset({"capabilities"})

_KONSOLE_SESSION_RE = re.compile(r"^/Sessions/(\d+)$")
_KONSOLE_SERVICE_RE = re.compile(r"^(org\.kde\.konsole(?:-[0-9]+)?)$")


def _discover_explicit_or_which(
    override: str | None,
    env_var: str,
    names: Sequence[str],
    *,
    standard_paths: Sequence[Path] = (),
    which: Callable[[str], str | None] = shutil.which,
    env: Mapping[str, str] | None = None,
) -> str | None:
    env_map = os.environ if env is None else env
    explicit = (override if override is not None else env_map.get(env_var, "")).strip()
    if explicit:
        path = Path(explicit)
        if path.is_file():
            return str(path)
        if "/" in explicit or "\\" in explicit or os.sep in explicit:
            return None
        found = which(explicit)
        return found if found else None

    for candidate in names:
        found = which(candidate)
        if found:
            return found

    for path in standard_paths:
        if path.is_file():
            return str(path)
    return None


def discover_wt_binary(
    override: str | None = None,
    *,
    which: Callable[[str], str | None] = shutil.which,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Locate Windows Terminal ``wt.exe`` without mutating host state."""
    env_map = os.environ if env is None else env
    standard: list[Path] = []
    if os.name == "nt":
        local_app = env_map.get("LOCALAPPDATA", "").strip()
        if local_app:
            standard.append(Path(local_app) / "Microsoft" / "WindowsApps" / "wt.exe")
    return _discover_explicit_or_which(
        override, ENV_WT_BIN, ("wt.exe", "wt"),
        standard_paths=standard, which=which, env=env_map,
    )


def discover_tabby_binary(
    override: str | None = None,
    *,
    which: Callable[[str], str | None] = shutil.which,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Locate the Tabby CLI executable without mutating host state."""
    env_map = os.environ if env is None else env
    standard: list[Path] = []
    if os.name == "nt":
        for var, sub in (
            ("LOCALAPPDATA", ("Programs", "Tabby", "Tabby.exe")),
            ("ProgramFiles", ("Tabby", "Tabby.exe")),
        ):
            base = env_map.get(var, "").strip()
            if base:
                standard.append(Path(base).joinpath(*sub))
    else:
        standard.extend([
            Path("/usr/bin/tabby"),
            Path("/Applications/Tabby.app/Contents/MacOS/Tabby"),
        ])
    return _discover_explicit_or_which(
        override, ENV_TABBY_BIN, ("tabby", "Tabby.exe", "tabby.exe"),
        standard_paths=standard, which=which, env=env_map,
    )


def discover_konsole_binary(
    override: str | None = None,
    *,
    which: Callable[[str], str | None] = shutil.which,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Locate KDE ``konsole`` without mutating host state."""
    return _discover_explicit_or_which(
        override, ENV_KONSOLE_BIN, ("konsole",),
        standard_paths=(Path("/usr/bin/konsole"),),
        which=which, env=env,
    )


def discover_qdbus_binary(
    override: str | None = None,
    *,
    which: Callable[[str], str | None] = shutil.which,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Locate ``qdbus`` / ``qdbus6`` for Konsole D-Bus inspection and control."""
    return _discover_explicit_or_which(
        override, ENV_QDBUS_BIN, ("qdbus6", "qdbus", "qdbus-qt5"),
        standard_paths=(Path("/usr/bin/qdbus6"), Path("/usr/bin/qdbus")),
        which=which, env=env,
    )


def backend_supported_ops(backend: TerminalBackend) -> frozenset[str]:
    """Return the validated subset of ``terminal-control-v1`` ops supported by ``backend``."""
    raw = getattr(backend, "supported_ops", None)
    if callable(raw):
        ops = frozenset(raw())
    elif isinstance(raw, (set, frozenset, tuple, list)):
        ops = frozenset(raw)
    else:
        ops = FULL_OPS
    return (ops & FULL_OPS) | CAPABILITIES_ONLY_OPS


class NullTerminalBackend:
    """Headless fallback driver when no GUI terminal emulator is installed."""

    @property
    def name(self) -> str:
        return "none"

    def is_available(self) -> bool:
        return False

    def executable_path(self) -> str | None:
        return None

    def incarnation(self) -> str | None:
        return None

    def supported_ops(self) -> frozenset[str]:
        return CAPABILITIES_ONLY_OPS

    def list_panes(self, *, timeout_s: float | None = None) -> list[TerminalPane]:
        raise TerminalControlError("no terminal driver is available on this host", code="backend-unavailable")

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
        raise TerminalControlError("no terminal driver is available on this host", code="backend-unavailable")

    def focus_pane(self, pane_id: int, *, expected_incarnation: str | None = None) -> None:
        raise TerminalControlError("no terminal driver is available on this host", code="backend-unavailable")

    def close_pane(
        self,
        pane_id: int,
        *,
        timeout_s: float | None = None,
        expected_incarnation: str | None = None,
    ) -> None:
        raise TerminalControlError("no terminal driver is available on this host", code="backend-unavailable")

    def set_tab_title(
        self,
        pane_id: int,
        title: str,
        *,
        expected_incarnation: str | None = None,
    ) -> None:
        raise TerminalControlError("no terminal driver is available on this host", code="backend-unavailable")


class WindowsTerminalBackend:
    """Open-only driver for Windows Terminal (``wt.exe``)."""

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
        return "wt"

    def executable_path(self) -> str | None:
        return discover_wt_binary(self._executable)

    def is_available(self) -> bool:
        return self.executable_path() is not None

    def incarnation(self) -> str | None:
        return None

    def supported_ops(self) -> frozenset[str]:
        return OPEN_ONLY_OPS

    @staticmethod
    def _escape_wt_arg(arg: str) -> str:
        # Windows Terminal parses bare ';' as a subcommand separator.
        return arg.replace(";", r"\;")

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
        binary = self.executable_path()
        if not binary:
            raise TerminalControlError(
                "Windows Terminal executable (wt.exe) not found",
                code="backend-unavailable",
            )
        target_win = "new" if new_window else (str(window_id) if window_id is not None else "0")
        cmd: list[str] = [binary, "-w", target_win, "new-tab"]
        if cwd:
            cmd.extend(["-d", self._escape_wt_arg(cwd)])
        if tab_title:
            cmd.extend(["--title", self._escape_wt_arg(tab_title), "--suppressApplicationTitle"])
        if argv:
            cmd.append("--")
            cmd.extend(self._escape_wt_arg(item) for item in argv)
        effective_timeout = self._timeout_s if timeout_s is None else max(0.1, float(timeout_s))
        try:
            proc = self._runner(
                cmd,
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
                f"wt.exe timed out after {effective_timeout:.1f}s",
                code="timeout",
            ) from exc
        except OSError as exc:
            raise TerminalControlError(
                f"wt.exe could not be launched: {exc}",
                code="backend-unavailable",
            ) from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[:400] or f"exit code {proc.returncode}"
            raise TerminalControlError(f"wt.exe failed: {detail}", code="command-failed")
        return {
            "pane_id": None,
            "tab_id": None,
            "window_id": window_id,
            "title_applied": bool(tab_title),
            "launched": True,
        }

    def list_panes(self, *, timeout_s: float | None = None) -> list[TerminalPane]:
        raise TerminalControlError("Windows Terminal does not expose live pane listing", code="unsupported-op")

    def focus_pane(self, pane_id: int, *, expected_incarnation: str | None = None) -> None:
        raise TerminalControlError("Windows Terminal does not expose pane focus control", code="unsupported-op")

    def close_pane(
        self,
        pane_id: int,
        *,
        timeout_s: float | None = None,
        expected_incarnation: str | None = None,
    ) -> None:
        raise TerminalControlError("Windows Terminal does not expose pane close control", code="unsupported-op")

    def set_tab_title(
        self,
        pane_id: int,
        title: str,
        *,
        expected_incarnation: str | None = None,
    ) -> None:
        raise TerminalControlError("Windows Terminal does not expose post-launch tab title updates", code="unsupported-op")


class TabbyBackend:
    """Open-only CLI driver for Tabby (``tabby run`` / ``tabby open``)."""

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
        return "tabby"

    def executable_path(self) -> str | None:
        return discover_tabby_binary(self._executable)

    def is_available(self) -> bool:
        return self.executable_path() is not None

    def incarnation(self) -> str | None:
        return None

    def supported_ops(self) -> frozenset[str]:
        return OPEN_ONLY_OPS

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
        binary = self.executable_path()
        if not binary:
            raise TerminalControlError("Tabby executable not found", code="backend-unavailable")
        if argv:
            cmd = [binary, "run", *argv]
        else:
            cmd = [binary, "open", cwd or str(Path.home())]
        effective_timeout = self._timeout_s if timeout_s is None else max(0.1, float(timeout_s))
        run_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": effective_timeout,
            **no_window_kwargs(),
        }
        if cwd and Path(cwd).is_dir():
            run_kwargs["cwd"] = cwd
        try:
            proc = self._runner(cmd, **run_kwargs)
        except subprocess.TimeoutExpired as exc:
            raise TerminalControlError(
                f"tabby CLI timed out after {effective_timeout:.1f}s",
                code="timeout",
            ) from exc
        except OSError as exc:
            raise TerminalControlError(
                f"tabby CLI could not be launched: {exc}",
                code="backend-unavailable",
            ) from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[:400] or f"exit code {proc.returncode}"
            raise TerminalControlError(f"tabby CLI failed: {detail}", code="command-failed")
        return {
            "pane_id": None,
            "tab_id": None,
            "window_id": None,
            "title_applied": False,
            "launched": True,
        }

    def list_panes(self, *, timeout_s: float | None = None) -> list[TerminalPane]:
        raise TerminalControlError("Tabby CLI does not expose live pane listing without a plugin", code="unsupported-op")

    def focus_pane(self, pane_id: int, *, expected_incarnation: str | None = None) -> None:
        raise TerminalControlError("Tabby CLI does not expose pane focus control without a plugin", code="unsupported-op")

    def close_pane(
        self,
        pane_id: int,
        *,
        timeout_s: float | None = None,
        expected_incarnation: str | None = None,
    ) -> None:
        raise TerminalControlError("Tabby CLI does not expose pane close control without a plugin", code="unsupported-op")

    def set_tab_title(
        self,
        pane_id: int,
        title: str,
        *,
        expected_incarnation: str | None = None,
    ) -> None:
        raise TerminalControlError("Tabby CLI does not expose post-launch tab title updates without a plugin", code="unsupported-op")


class KonsoleBackend:
    """KDE Konsole driver using D-Bus (``qdbus``) when available and ``konsole --new-tab``."""

    def __init__(
        self,
        *,
        executable: str | None = None,
        qdbus_executable: str | None = None,
        timeout_s: float = DEFAULT_COMMAND_TIMEOUT_S,
        runner: SubprocessRunner = subprocess.run,
    ) -> None:
        self._executable = executable
        self._qdbus_executable = qdbus_executable
        self._timeout_s = max(0.5, float(timeout_s))
        self._runner = runner

    @property
    def name(self) -> str:
        return "konsole"

    def executable_path(self) -> str | None:
        return discover_konsole_binary(self._executable)

    def _qdbus_path(self) -> str | None:
        return discover_qdbus_binary(self._qdbus_executable)

    def is_available(self) -> bool:
        return self.executable_path() is not None

    def supported_ops(self) -> frozenset[str]:
        if self._qdbus_path() is not None:
            return FULL_OPS
        return OPEN_ONLY_OPS

    def _run_cmd(self, argv: list[str], *, timeout_s: float | None = None) -> subprocess.CompletedProcess[str]:
        effective_timeout = self._timeout_s if timeout_s is None else max(0.1, float(timeout_s))
        try:
            return self._runner(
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
                f"{argv[0]} timed out after {effective_timeout:.1f}s",
                code="timeout",
            ) from exc
        except OSError as exc:
            raise TerminalControlError(
                f"{argv[0]} could not be launched: {exc}",
                code="backend-unavailable",
            ) from exc

    def _select_service(self, *, timeout_s: float | None = None) -> str | None:
        qdbus = self._qdbus_path()
        if not qdbus:
            return None
        env_service = os.environ.get("KONSOLE_DBUS_SERVICE", "").strip()
        if env_service and _KONSOLE_SERVICE_RE.fullmatch(env_service):
            return env_service
        try:
            proc = self._run_cmd([qdbus], timeout_s=timeout_s)
        except TerminalControlError:
            return None
        if proc.returncode != 0:
            return None
        services = sorted(
            line.strip()
            for line in (proc.stdout or "").splitlines()
            if _KONSOLE_SERVICE_RE.fullmatch(line.strip())
        )
        return services[0] if len(services) == 1 else None

    def incarnation(self) -> str | None:
        service = self._select_service()
        return f"konsole:dbus:{service}" if service else None

    def _require_dbus_service(
        self,
        *,
        expected_incarnation: str | None = None,
        timeout_s: float | None = None,
    ) -> tuple[str, str]:
        qdbus = self._qdbus_path()
        if not qdbus:
            raise TerminalControlError("qdbus is not available for Konsole D-Bus control", code="unsupported-op")
        service = self._select_service(timeout_s=timeout_s)
        if not service:
            raise TerminalControlError("no unambiguous running Konsole D-Bus service found", code="unavailable")
        inc = f"konsole:dbus:{service}"
        if expected_incarnation is not None and inc != expected_incarnation:
            raise TerminalControlError(
                "Konsole D-Bus service changed after target lookup; inspect terminal.list and retry",
                code="unavailable",
            )
        return qdbus, service

    @staticmethod
    def _proc_cwd(pid_text: str) -> str:
        try:
            pid = int(pid_text.strip())
        except ValueError:
            return ""
        if pid <= 0:
            return ""
        try:
            return os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            return ""

    def list_panes(self, *, timeout_s: float | None = None) -> list[TerminalPane]:
        qdbus, service = self._require_dbus_service(timeout_s=timeout_s)
        proc = self._run_cmd([qdbus, service], timeout_s=timeout_s)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[:400] or f"exit code {proc.returncode}"
            raise TerminalControlError(f"Konsole D-Bus inspection failed: {detail}", code="command-failed")
        session_ids: list[int] = []
        for raw_line in (proc.stdout or "").splitlines():
            match = _KONSOLE_SESSION_RE.match(raw_line.strip())
            if match:
                session_ids.append(int(match.group(1)))
        panes: list[TerminalPane] = []
        for sid in sorted(session_ids):
            obj = f"/Sessions/{sid}"
            tab_title = self._run_cmd([qdbus, service, obj, "org.kde.konsole.Session.title", "1"], timeout_s=timeout_s).stdout.strip()
            pane_title = self._run_cmd([qdbus, service, obj, "org.kde.konsole.Session.title", "0"], timeout_s=timeout_s).stdout.strip()
            pid_out = self._run_cmd([qdbus, service, obj, "org.kde.konsole.Session.processId"], timeout_s=timeout_s).stdout.strip()
            cwd = self._proc_cwd(pid_out)
            wt_id = infer_worktree_id(tab_title=tab_title, title=pane_title, cwd=cwd)
            machine = infer_machine_tag(tab_title=tab_title)
            panes.append(
                TerminalPane(
                    pane_id=sid,
                    tab_id=sid,
                    window_id=1,
                    title=pane_title,
                    tab_title=tab_title,
                    cwd=cwd,
                    is_active=False,
                    workspace="default",
                    worktree_id=wt_id,
                    machine=machine,
                )
            )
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
        binary = self.executable_path()
        if not binary:
            raise TerminalControlError("Konsole executable not found", code="backend-unavailable")
        cmd: list[str] = [binary]
        if not new_window:
            cmd.append("--new-tab")
        if cwd:
            cmd.extend(["--workdir", cwd])
        if argv:
            cmd.append("-e")
            cmd.extend(argv)
        proc = self._run_cmd(cmd, timeout_s=timeout_s)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[:400] or f"exit code {proc.returncode}"
            raise TerminalControlError(f"konsole failed: {detail}", code="command-failed")
        return {
            "pane_id": None,
            "tab_id": None,
            "window_id": window_id,
            "title_applied": False,
            "launched": True,
        }

    def focus_pane(self, pane_id: int, *, expected_incarnation: str | None = None) -> None:
        qdbus, service = self._require_dbus_service(expected_incarnation=expected_incarnation)
        proc = self._run_cmd([qdbus, service, "/Windows/1", "org.kde.konsole.Window.setCurrentSession", str(pane_id)])
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[:400] or f"exit code {proc.returncode}"
            raise TerminalControlError(f"Konsole focus failed: {detail}", code="command-failed")

    def close_pane(
        self,
        pane_id: int,
        *,
        timeout_s: float | None = None,
        expected_incarnation: str | None = None,
    ) -> None:
        qdbus, service = self._require_dbus_service(expected_incarnation=expected_incarnation, timeout_s=timeout_s)
        proc = self._run_cmd([qdbus, service, f"/Sessions/{pane_id}", "org.kde.konsole.Session.close"], timeout_s=timeout_s)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[:400] or f"exit code {proc.returncode}"
            raise TerminalControlError(f"Konsole close failed: {detail}", code="command-failed")

    def set_tab_title(
        self,
        pane_id: int,
        title: str,
        *,
        expected_incarnation: str | None = None,
    ) -> None:
        qdbus, service = self._require_dbus_service(expected_incarnation=expected_incarnation)
        proc = self._run_cmd([qdbus, service, f"/Sessions/{pane_id}", "org.kde.konsole.Session.setTitle", "1", title])
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[:400] or f"exit code {proc.returncode}"
            raise TerminalControlError(f"Konsole setTitle failed: {detail}", code="command-failed")


def _instantiate_driver(
    driver_name: str,
    *,
    timeout_s: float = DEFAULT_COMMAND_TIMEOUT_S,
    strip_pane_hint: bool = True,
) -> TerminalBackend:
    if driver_name == "wezterm":
        return WezTermCliBackend(timeout_s=timeout_s, strip_pane_hint=strip_pane_hint)
    if driver_name == "konsole":
        return KonsoleBackend(timeout_s=timeout_s)
    if driver_name == "tabby":
        return TabbyBackend(timeout_s=timeout_s)
    if driver_name == "wt":
        return WindowsTerminalBackend(timeout_s=timeout_s)
    if driver_name == "none":
        return NullTerminalBackend()
    raise TerminalControlError(
        f"unknown terminal driver {driver_name!r}; expected one of auto, {', '.join(DRIVER_NAMES)}",
        code="invalid-request",
    )


def discover_available_drivers(
    *,
    timeout_s: float = DEFAULT_COMMAND_TIMEOUT_S,
    strip_pane_hint: bool = True,
) -> list[str]:
    """Return every concrete terminal driver whose executable is installed on this host."""
    found: list[str] = []
    for name in ("wezterm", "konsole", "tabby", "wt"):
        backend = _instantiate_driver(name, timeout_s=timeout_s, strip_pane_hint=strip_pane_hint)
        if backend.is_available():
            found.append(name)
    return found


def resolve_terminal_backend(
    *,
    driver: str | None = None,
    timeout_s: float = DEFAULT_COMMAND_TIMEOUT_S,
    strip_pane_hint: bool = True,
    env: Mapping[str, str] | None = None,
) -> TerminalBackend:
    """Resolve the active :class:`TerminalBackend` from explicit selection or host auto-detection.

    Never requires WezTerm: honors ``AGENT_WORKTREES_TERMINAL_DRIVER`` (or explicit ``driver``),
    and in ``auto`` mode prefers the active session's terminal environment hint before falling
    back across installed drivers (``wezterm`` -> ``konsole`` -> ``tabby`` -> ``wt`` -> ``none``).
    """
    env_map = os.environ if env is None else env
    raw = driver if driver is not None else env_map.get(ENV_TERMINAL_DRIVER, "auto")
    selected = (raw or "auto").strip().lower()
    if selected != "auto":
        return _instantiate_driver(selected, timeout_s=timeout_s, strip_pane_hint=strip_pane_hint)

    # 1. Prefer the terminal actively hosting this session if its driver is installed.
    active_hints: list[str] = []
    if env_map.get("WEZTERM_PANE", "").strip() or env_map.get("WEZTERM_UNIX_SOCKET", "").strip():
        active_hints.append("wezterm")
    if env_map.get("KONSOLE_DBUS_SERVICE", "").strip() or env_map.get("KONSOLE_VERSION", "").strip():
        active_hints.append("konsole")
    if (
        env_map.get("TERM_PROGRAM", "").strip().casefold() == "tabby"
        or env_map.get("TABBY_CONFIG_DIRECTORY", "").strip()
    ):
        active_hints.append("tabby")
    if env_map.get("WT_SESSION", "").strip():
        active_hints.append("wt")

    checked: set[str] = set()
    for name in (*active_hints, "wezterm", "konsole", "tabby", "wt"):
        if name in checked:
            continue
        checked.add(name)
        candidate = _instantiate_driver(name, timeout_s=timeout_s, strip_pane_hint=strip_pane_hint)
        if candidate.is_available():
            return candidate
    return NullTerminalBackend()
