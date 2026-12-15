"""Session-scoped tmux/psmux options for programmatic ``new-session`` creation.

Matches ``worktree-manager/bin/session-options.{sh,ps1}`` so sessions created
headlessly (``embody``, ``pane_create``, ``remux``) have the worktree status
bar and input behaviors configured immediately, including when attached
directly from a terminal emulator (e.g. WezTerm) without going through
``launch-session.{sh,ps1}``.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from agent_procutil import no_window_kwargs

from . import config as cfg

_TMUX_SESSION_OPTIONS: tuple[tuple[str, str, bool], ...] = (
    ("status", "on", False),
    ("status-interval", "15", False),
    ("status-left-length", "100", False),
    ("status-left", "#{@aw_ctx} ", False),
    ("status-right-length", "150", False),
    ("status-right", "#{@aw_seg} %H:%M ", False),
    ("window-status-format", " ", True),
    ("window-status-current-format", " ", True),
    ("mouse", "on", False),
    ("focus-events", "on", False),
)

_TMUX_REMAIN_ON_EXIT: tuple[str, str, bool] = ("remain-on-exit", "failed", True)

_PSMUX_SESSION_OPTIONS: tuple[tuple[str, str], ...] = (
    ("status", "on"),
    ("status-interval", "15"),
    ("status-left-length", "100"),
    ("status-left", "#{@aw_ctx} "),
    ("status-right-length", "150"),
    ("status-right", "#{@aw_seg} %H:%M "),
    ("window-status-format", " "),
    ("window-status-current-format", " "),
    ("mouse", "on"),
    ("scroll-enter-copy-mode", "off"),
    ("pwsh-mouse-selection", "off"),
)


def _is_psmux_binary(mux_bin: str) -> bool:
    name = mux_bin.replace("\\", "/").rsplit("/", 1)[-1].casefold().removesuffix(".exe")
    return name == "psmux"


def _build_tmux_batch_argv(
    mux_bin: str,
    session: str,
    options: tuple[tuple[str, str, bool], ...],
) -> list[str]:
    argv: list[str] = [mux_bin]
    for index, (option, value, is_window) in enumerate(options):
        if index > 0:
            argv.append(";")
        argv.append("set-option")
        if is_window:
            argv.append("-w")
        argv.extend(["-t", session, option, value])
    return argv


def _psmux_passthrough_fragment() -> Path | None:
    """Resolve ``psmux-passthrough.conf`` from Manager's launcher dir, with legacy fallback."""
    try:
        from .manager_launch_cli import _usable_worktree_manager_launcher_dir

        launch_dir = _usable_worktree_manager_launcher_dir()
        if launch_dir is not None:
            managed = launch_dir / "psmux-passthrough.conf"
            if managed.is_file():
                return managed
    except Exception:
        pass
    try:
        legacy = cfg.install_dir() / "bin" / "psmux-passthrough.conf"
    except Exception:
        return None
    return legacy if legacy.is_file() else None


def apply_mux_session_options(
    session: str,
    *,
    mux: str | None = None,
    timeout: float = 5.0,
) -> bool:
    """Apply canonical per-session status bar and input options (best-effort).

    Strictly scoped to ``-t <session>`` (never ``-g``) so personal tmux/psmux
    configs and unrelated sessions are untouched. Failures never raise.
    """
    if not session or not session.strip():
        return False
    from . import sessions

    mux_bin = sessions._mux_bin(mux)
    if not _is_psmux_binary(mux_bin):
        argv = _build_tmux_batch_argv(mux_bin, session, _TMUX_SESSION_OPTIONS)
        try:
            primary = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                **no_window_kwargs(),
            )
        except (OSError, subprocess.SubprocessError):
            return False
        # Applied separately so older tmux (<3.2) without `remain-on-exit failed`
        # never aborts the status-bar batch above.
        try:
            subprocess.run(
                _build_tmux_batch_argv(mux_bin, session, (_TMUX_REMAIN_ON_EXIT,)),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                **no_window_kwargs(),
            )
        except (OSError, subprocess.SubprocessError):
            pass
        return primary.returncode == 0

    all_ok = True
    for option, value in _PSMUX_SESSION_OPTIONS:
        try:
            result = subprocess.run(
                [mux_bin, "set-option", "-t", session, option, value],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                **no_window_kwargs(),
            )
            if result.returncode != 0:
                all_ok = False
        except (OSError, subprocess.SubprocessError):
            all_ok = False
    fragment = _psmux_passthrough_fragment()
    if fragment is not None:
        try:
            subprocess.run(
                [mux_bin, "source-file", "-t", session, str(fragment)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                **no_window_kwargs(),
            )
        except (OSError, subprocess.SubprocessError):
            pass
    return all_ok
