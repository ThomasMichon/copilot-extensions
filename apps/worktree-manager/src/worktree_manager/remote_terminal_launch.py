"""Package a target's ordinary launch command without invoking either engine."""

from __future__ import annotations

import base64
import re
import shlex
from typing import Any

from machine_transport import (
    entry_physical_host,
    known_environment_label,
    resolve_machine_selection,
    resolve_ssh_target,
    wrap_remote_command,
)

from . import machine_roster


def _resolve_target_origin(
    selected: Any,
    alias: str,
    shell: str,
    fallback_machine: str,
    fallback_env: str | None,
) -> tuple[str, str]:
    """Derive canonical ``(machine, env)`` from a resolved ``MachineSelection``."""
    entry = selected.entry
    target = getattr(selected, "target", None)
    target_machine = str(getattr(target, "machine", "") or "").strip()
    if not target_machine and entry is not None:
        try:
            target_machine = str(entry_physical_host(entry) or "").strip()
        except Exception:
            target_machine = str(getattr(entry, "key", "") or "").strip()
    if not target_machine:
        target_machine = fallback_machine.strip()

    target_env = known_environment_label(str(getattr(target, "environment", "") or ""))
    if not target_env and entry is not None:
        target_env = known_environment_label(str(getattr(entry, "execution_platform", "") or ""))
    if not target_env and entry is not None:
        for ssh_env in getattr(entry, "ssh_environments", ()) or ():
            if str(getattr(ssh_env, "alias", "") or "").casefold() == alias.casefold():
                target_env = known_environment_label(str(getattr(ssh_env, "name", "") or ""))
                if target_env:
                    break
    if not target_env and entry is not None:
        target_env = known_environment_label(str(getattr(entry, "environment", "") or ""))
    if not target_env:
        target_env = known_environment_label(str(fallback_env or ""))
    if not target_env:
        shell_low = shell.strip().lower()
        target_env = (
            "windows"
            if shell_low in {"pwsh", "powershell", "pwsh.exe", "powershell.exe", "cmd", "cmd.exe"}
            else "linux"
        )
    return target_machine, target_env


def shell_command(shell: str, argv: list[str]) -> str:
    shell = shell.lower()
    if shell in {"pwsh", "powershell", "pwsh.exe", "powershell.exe"}:
        script = "& " + " ".join("'" + part.replace("'", "''") + "'" for part in argv)
        encoded = base64.b64encode((script + "; exit $LASTEXITCODE").encode("utf-16le")).decode("ascii")
        return f"{shell} -NoProfile -EncodedCommand {encoded}"
    if shell not in {"bash", "sh", "zsh"}:
        raise ValueError("Remote launch requires a supported explicit shell")
    return wrap_remote_command(shell, shlex.join(argv))


def plan(
    project: str, machine: str, environment: str | None, *,
    worktree_id: str | None, new: bool, base: bool, bare_resume: bool,
    no_mux: bool, seed: str | None,
    copilot_args: tuple[str, ...] | list[str] | None = None,
) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", project):
        raise ValueError("Invalid source project")
    if (base or bare_resume) and seed:
        raise ValueError("A prompt requires New or ordinary Resume")
    entries = machine_roster.selected_entries(project)
    selected = resolve_machine_selection(entries, machine, environment, allow_physical_context=True)
    if selected.entry is None:
        raise ValueError(f"No configured SSH destination for {machine!r}")
    alias, shell = resolve_ssh_target(selected.entry)
    if not alias or alias.startswith("-") or not shell:
        raise ValueError(f"No usable SSH profile for {machine!r}")
    args = ["--new"] if new else ["--base"] if base else ["--worktree-id", worktree_id or ""]
    if bare_resume:
        args.append("--bare-resume")
    if no_mux:
        args.append("--no-mux")
    if seed:
        args += ["--stage-launch-seed", "--seed=" + seed]
    if copilot_args:
        args += ["--", *copilot_args]
    target_machine, target_env = _resolve_target_origin(
        selected, alias, shell, machine, environment,
    )
    origin_env_id = (
        f"{target_machine.lower()}:{target_env.lower()}"
        if target_machine and target_env else ""
    )
    tab_title = ""
    if worktree_id:
        from . import terminal_bridge

        badge = terminal_bridge.format_machine_tag(target_machine, target_env).strip("[]")
        tab_title = f"[{badge}] {worktree_id}" if badge else worktree_id
    return {
        "action": "remote", "ssh_alias": alias,
        "remote_command": shell_command(shell, [project, *args]),
        "worktree_id": worktree_id, "remote_terminal_handoff_version": 1,
        "target_machine": target_machine,
        "target_env": target_env,
        "origin_env_id": origin_env_id,
        "tab_title": tab_title,
    }
