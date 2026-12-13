"""Direct attach, generalized SSH/venue transport, and native shell lease wrapping for terminal bridge."""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Sequence
from pathlib import Path

from . import remote_terminal_launch

_SAFE_MUX_SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SAFE_PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_SAFE_WORKTREE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def validate_safe_token(value: str, pattern: re.Pattern[str], label: str) -> str:
    text = (value or "").strip()
    if not pattern.fullmatch(text):
        raise ValueError(f"invalid {label}: {value!r}")
    return text


def wrap_remote_attach_argv(
    inner_argv: Sequence[str],
    *,
    script: Path | None,
    worktree_id: str = "",
    origin_env_id: str = "",
    machine: str = "",
    env: str = "",
    tab_title: str = "",
    is_windows: bool | None = None,
) -> list[str]:
    """Wrap any remote SSH/venue CLI argv in ``launch-session.{ps1,sh} --remote-attach``."""
    cmd = list(inner_argv)
    if not cmd:
        return []
    for part in cmd:
        if "\x00" in part or "\n" in part or "\r" in part:
            raise ValueError("remote attach argv contains disallowed control characters")
    if script is None:
        return cmd
    args = ["--remote-attach"]
    wt = worktree_id.strip()
    origin = origin_env_id.strip()
    mach = machine.strip()
    env_label = env.strip()
    title = re.sub(r"[\r\n\t\x00]+", " ", tab_title or "").strip()
    if wt:
        args += ["--worktree-id", wt]
    if origin:
        args += ["--origin-env-id", origin]
    if mach:
        args += ["--machine", mach]
    if env_label:
        args += ["--env", env_label]
    if title:
        args += ["--tab-title", title[:120]]
    args += ["--", *cmd]
    win = (os.name == "nt") if is_windows is None else is_windows
    if win:
        return ["pwsh.exe", "-NoProfile", "-NoLogo", "-File", str(script), *args]
    return ["bash", str(script), *args]


def _resolve_remote_transport_argv(
    *,
    transport_argv: Sequence[str] | None,
    ssh_alias: str | None,
    ssh_shell: str | None,
    is_windows: bool,
    remote_inner_argv: list[str],
) -> list[str]:
    """Build remote transport argv for plain ``ssh``, ``agent-ssh``, or ``agent-* ssh``/venue CLIs."""
    if transport_argv:
        prefix = [str(part) for part in transport_argv if str(part)]
        if not prefix:
            return []
        for part in prefix:
            if "\x00" in part or "\n" in part or "\r" in part:
                raise ValueError("transport_argv contains disallowed control characters")
        if prefix[-1] in {"--", "--remote-cmd"} or Path(prefix[0]).stem.lower() == "ssh":
            shell = (ssh_shell or ("pwsh" if is_windows else "bash")).strip().lower()
            remote_cmd = remote_terminal_launch.shell_command(shell, remote_inner_argv)
            return [*prefix, remote_cmd]
        return prefix
    alias = (ssh_alias or "").strip()
    if alias and not alias.startswith("-") and not any(ch.isspace() for ch in alias):
        shell = (ssh_shell or ("pwsh" if is_windows else "bash")).strip().lower()
        remote_cmd = remote_terminal_launch.shell_command(shell, remote_inner_argv)
        return ["ssh", "-t", alias, remote_cmd]
    return []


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
    transport_argv: Sequence[str] | None = None,
    local_mux_bin: str | None = None,
    project_command: str | None = None,
    wrap_remote_script: Path | None = None,
    origin_env_id: str = "",
    machine: str = "",
    tab_title: str = "",
    host_is_windows: bool | None = None,
) -> list[str]:
    """Build a direct zero-Picker attach command for a local or remote worktree/venue."""
    safe_project = validate_safe_token(project, _SAFE_PROJECT_RE, "project")
    safe_wt = validate_safe_token(worktree_id, _SAFE_WORKTREE_ID_RE, "worktree_id")
    norm_env = (env or "").strip().lower()
    is_windows = norm_env in {"win", "windows"} or (not norm_env and os.name == "nt")

    if mux_live and mux_session:
        safe_session = validate_safe_token(mux_session, _SAFE_MUX_SESSION_RE, "mux_session")
        if is_local:
            mux_bin = local_mux_bin or ("psmux" if is_windows else "tmux")
            # psmux rejects tmux's '=' exact-match prefix; use bare targets for psmux.
            is_psmux = Path(mux_bin).stem.lower() == "psmux"
            target = safe_session if is_psmux else f"={safe_session}"
            return [mux_bin, "attach-session", "-t", target]
        shell = (ssh_shell or ("pwsh" if is_windows else "bash")).strip().lower()
        remote_inner = (
            ["psmux", "attach-session", "-t", safe_session]
            if shell in {"pwsh", "powershell", "pwsh.exe", "powershell.exe"}
            else ["tmux", "attach-session", "-t", f"={safe_session}"]
        )
        inner = _resolve_remote_transport_argv(
            transport_argv=transport_argv,
            ssh_alias=ssh_alias,
            ssh_shell=ssh_shell,
            is_windows=is_windows,
            remote_inner_argv=remote_inner,
        )
        return wrap_remote_attach_argv(
            inner,
            script=wrap_remote_script,
            worktree_id=safe_wt,
            origin_env_id=origin_env_id,
            machine=machine,
            env=env,
            tab_title=tab_title,
            is_windows=host_is_windows,
        )

    if is_local:
        cmd = (project_command or safe_project).strip()
        return [cmd, "--worktree-id", safe_wt]

    inner = _resolve_remote_transport_argv(
        transport_argv=transport_argv,
        ssh_alias=ssh_alias,
        ssh_shell=ssh_shell,
        is_windows=is_windows,
        remote_inner_argv=[safe_project, "--worktree-id", safe_wt],
    )
    return wrap_remote_attach_argv(
        inner,
        script=wrap_remote_script,
        worktree_id=safe_wt,
        origin_env_id=origin_env_id,
        machine=machine,
        env=env,
        tab_title=tab_title,
        is_windows=host_is_windows,
    )


def build_parked_resume_argv(
    *,
    project: str,
    worktree_id: str,
    machine: str = "",
    title: str = "",
    origin_env_id: str = "",
    ssh_alias: str | None = None,
    ssh_shell: str | None = None,
    transport_argv: Sequence[str] | None = None,
    manager_command: Sequence[str] | None = None,
) -> list[str]:
    """Build a safe parked-tab prompt command that waits for explicit one-key Resume."""
    safe_project = validate_safe_token(project, _SAFE_PROJECT_RE, "project")
    safe_wt = validate_safe_token(worktree_id, _SAFE_WORKTREE_ID_RE, "worktree_id")
    base = list(manager_command) if manager_command else [sys.executable, "-m", "worktree_manager"]
    argv = [*base, "terminal", "parked-prompt", "--project", safe_project, "--worktree-id", safe_wt]
    if machine.strip():
        argv.extend(["--machine", machine.strip()])
    if origin_env_id.strip():
        argv.extend(["--origin-env-id", origin_env_id.strip()])
    if ssh_alias and ssh_shell:
        argv.extend(["--ssh-alias", ssh_alias.strip(), "--ssh-shell", ssh_shell.strip()])
    if transport_argv:
        for part in transport_argv:
            tok = str(part)
            if tok and not any(ch in tok for ch in ("\x00", "\n", "\r")):
                argv.extend(["--transport-arg", tok])
    clean_title = re.sub(r"[\r\n\t\x00]+", " ", title or "").strip()
    if clean_title:
        argv.extend(["--title", clean_title[:120]])
    return argv
