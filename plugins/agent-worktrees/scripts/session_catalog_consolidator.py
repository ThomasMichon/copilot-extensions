"""Single-hook session launcher surface and static command-catalog consolidator.

Invoked once per session from ``agent-worktrees`` ``sessionStart`` so static
command-catalog plugins (``agent-bridge``, ``agent-containers``,
``agent-logger``, ``agent-machines``, ``agent-mcp``, ``agent-pull-requests``,
``agent-vault``) do not spawn separate per-plugin PowerShell/Python hooks on
every session launch (#15385).

In one in-process, stdlib-only pass this module:
1. Materializes thin launcher forwarders under
   ``<session-state>/<sessionId>/.local/bin/`` pointing at each active sibling
   plugin's payload-local ``bin/`` shim.
2. Renders and atomically writes per-plugin static command-catalog guidance
   files (``instructions/<plugin>/session-guidance.instructions.md``) for
   sibling plugins that retired their own ``write-session-guidance`` hook, plus
   one consolidated ``instructions/copilot-extensions/command-catalog.instructions.md``
   index.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import tempfile
from contextlib import redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_SESSION_IDENTIFIER = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,127})$")
_COMMAND_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_CMD_UNSAFE = frozenset('%"&|^<>\r\n')
_MAX_SCRIPT_BYTES = 64 * 1024
_GUIDANCE_MAX_BYTES = 8 * 1024


@dataclass(frozen=True)
class ConsolidatedCommand:
    plugin: str
    command_id: str
    launcher_path: Path
    target_path: Path
    purpose: str


@dataclass(frozen=True)
class ConsolidationResult:
    session_dir: Path
    bin_dir: Path
    commands: tuple[ConsolidatedCommand, ...]
    written_guidance: tuple[str, ...]


def _is_link_or_reparse(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return True
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def _safe_subdir(parent: Path, name: str) -> Path | None:
    target = parent / name
    try:
        target.mkdir(exist_ok=True)
    except OSError:
        return None
    if _is_link_or_reparse(target):
        return None
    try:
        resolved = target.resolve(strict=True)
        resolved.relative_to(parent.resolve(strict=True))
    except (OSError, ValueError):
        return None
    return resolved


def _atomic_write_text(
    target: Path,
    content: str,
    *,
    newline: str = "\n",
    executable: bool = False,
) -> bool:
    if target.exists() and _is_link_or_reparse(target):
        return False
    try:
        if target.is_file():
            existing = target.read_text(encoding="utf-8")
            if existing == content:
                if executable and os.name != "nt":
                    target.chmod(0o755)
                return True
    except OSError:
        pass
    tmp_path: Path | None = None
    try:
        fd, raw_tmp = tempfile.mkstemp(
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            text=True,
        )
        tmp_path = Path(raw_tmp)
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as stream:
            stream.write(content)
            stream.flush()
        if executable and os.name != "nt":
            tmp_path.chmod(0o755)
        os.replace(tmp_path, target)
        tmp_path = None
        return True
    except OSError:
        return False
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _resolve_contained_file(root: Path, rel_parts: tuple[str, ...]) -> Path | None:
    current = root
    for part in rel_parts:
        if not part or part in (".", "..") or "/" in part or "\\" in part:
            return None
        current = current / part
        if _is_link_or_reparse(current):
            return None
    try:
        info = current.stat()
        if not stat.S_ISREG(info.st_mode):
            return None
        resolved = current.resolve(strict=True)
        resolved.relative_to(root.resolve(strict=True))
    except (OSError, ValueError):
        return None
    return resolved


def _plugin_command_specs(plugin_dir: Path) -> list[tuple[str, str, str]]:
    """Return ``(command_id, relative_path, purpose)`` specs from ``payload-invocation.json``."""
    manifest_path = _resolve_contained_file(plugin_dir, ("payload-invocation.json",))
    if manifest_path is None:
        return []
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []
    if not isinstance(raw, dict):
        return []
    specs: list[tuple[str, str, str]] = []
    if isinstance(raw.get("command"), str):
        cmd_id = raw["command"].strip()
        purpose = str(raw.get("purpose") or "").strip()
        if _COMMAND_NAME.fullmatch(cmd_id):
            specs.append((cmd_id, f"bin/{cmd_id}", purpose))
    raw_commands = raw.get("commands")
    if isinstance(raw_commands, list):
        for item in raw_commands:
            if not isinstance(item, dict):
                continue
            cmd_id_obj = item.get("id") or item.get("command")
            if not isinstance(cmd_id_obj, str):
                continue
            cmd_id = cmd_id_obj.strip()
            if not _COMMAND_NAME.fullmatch(cmd_id):
                continue
            rel = str(item.get("relativePath") or f"bin/{cmd_id}").strip()
            purpose = str(item.get("purpose") or "").strip()
            specs.append((cmd_id, rel, purpose))
    return specs


def _has_own_guidance_hook(plugin_dir: Path) -> bool:
    hooks_path = _resolve_contained_file(plugin_dir, ("hooks.json",))
    if hooks_path is None:
        return False
    try:
        data = json.loads(hooks_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    session_start = (data.get("hooks") or {}).get("sessionStart")
    if not isinstance(session_start, list):
        return False
    return "write-session-guidance" in json.dumps(session_start)


def _render_emit_command_catalog(plugin_dir: Path, *, windows: bool) -> str:
    script = _resolve_contained_file(plugin_dir, ("scripts", "emit_command_catalog.py"))
    if script is None:
        return ""
    try:
        with script.open("rb") as stream:
            source = stream.read(_MAX_SCRIPT_BYTES + 1)
        if len(source) > _MAX_SCRIPT_BYTES:
            return ""
        namespace: dict[str, Any] = {
            "__file__": str(script),
            "__name__": "_consolidated_session_catalog",
        }
        with redirect_stdout(sys.stderr):
            exec(compile(source.decode("utf-8"), str(script), "exec"), namespace)
            render_fn = namespace.get("render_context")
            if not callable(render_fn):
                return ""
            context = render_fn(windows=windows)
        return context.strip() if isinstance(context, str) else ""
    except Exception:
        return ""


def _write_launcher_shims(
    bin_dir: Path,
    plugin_dir: Path,
    cmd_id: str,
    rel_path: str,
    *,
    windows: bool,
) -> tuple[Path, Path] | None:
    rel_parts = tuple(part for part in rel_path.replace("\\", "/").split("/") if part)
    if not rel_parts:
        return None
    if windows:
        ps1_parts = (*rel_parts[:-1], f"{rel_parts[-1]}.ps1")
        cmd_parts = (*rel_parts[:-1], f"{rel_parts[-1]}.cmd")
        ps1_target = _resolve_contained_file(plugin_dir, ps1_parts)
        cmd_target = _resolve_contained_file(plugin_dir, cmd_parts)
        primary_launcher: Path | None = None
        primary_target: Path | None = None
        if ps1_target is not None and "\r" not in str(ps1_target) and "\n" not in str(ps1_target):
            escaped = str(ps1_target).replace("'", "''")
            launcher = bin_dir / f"{cmd_id}.ps1"
            body = f"& '{escaped}' @args\nexit $LASTEXITCODE\n"
            if _atomic_write_text(launcher, body, newline="\n"):
                primary_launcher = launcher
                primary_target = ps1_target
        if cmd_target is not None and not any(
            ch in str(cmd_target) for ch in _CMD_UNSAFE
        ):
            launcher_cmd = bin_dir / f"{cmd_id}.cmd"
            body_cmd = f'@echo off\r\ncall "{cmd_target}" %*\r\n'
            if _atomic_write_text(launcher_cmd, body_cmd, newline=""):
                if primary_launcher is None:
                    primary_launcher = launcher_cmd
                    primary_target = cmd_target
        if primary_launcher is None or primary_target is None:
            return None
        return primary_launcher, primary_target

    posix_target = _resolve_contained_file(plugin_dir, rel_parts)
    if (
        posix_target is None
        or not os.access(posix_target, os.X_OK)
        or "\r" in str(posix_target)
        or "\n" in str(posix_target)
    ):
        return None
    escaped = str(posix_target).replace("'", "'\\''")
    launcher = bin_dir / cmd_id
    body = f"#!/bin/sh\nexec '{escaped}' \"$@\"\n"
    if not _atomic_write_text(launcher, body, newline="\n", executable=True):
        return None
    return launcher, posix_target


def _disabled_plugins(home_dir: Path, marketplace: str) -> set[str]:
    """Return plugin names explicitly disabled in Copilot settings.json."""
    copilot_home = Path(
        os.environ.get("COPILOT_HOME") or (home_dir / ".copilot")
    ).expanduser()
    settings_path = copilot_home / "settings.json"
    if not settings_path.is_file() or _is_link_or_reparse(settings_path):
        return set()
    try:
        raw = json.loads(settings_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return set()
    if not isinstance(raw, dict):
        return set()
    disabled: set[str] = set()
    installed = raw.get("installed_plugins")
    if isinstance(installed, list):
        for item in installed:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            mkt = item.get("marketplace")
            enabled = item.get("enabled")
            if (
                isinstance(name, str)
                and enabled is False
                and (not isinstance(mkt, str) or not mkt or mkt == marketplace)
            ):
                disabled.add(name)
    return disabled


def materialize_session_launchers_and_catalogs(
    session_id: str,
    *,
    home: Path | None = None,
    plugins_root: Path | None = None,
    windows: bool | None = None,
) -> ConsolidationResult | None:
    """Materialize ``$SESSION_STATE/.local/bin`` launchers and consolidated static catalogs."""
    if not isinstance(session_id, str) or not _SESSION_IDENTIFIER.fullmatch(session_id):
        return None
    windows = os.name == "nt" if windows is None else windows
    home_dir = home or Path.home()
    root = plugins_root or Path(__file__).resolve().parents[2]
    if not root.is_dir() or _is_link_or_reparse(root):
        return None

    copilot_dir = _safe_subdir(home_dir, ".copilot")
    if copilot_dir is None:
        return None
    state_root = _safe_subdir(copilot_dir, "session-state")
    if state_root is None:
        return None
    session_dir = _safe_subdir(state_root, session_id)
    if session_dir is None:
        return None
    local_dir = _safe_subdir(session_dir, ".local")
    if local_dir is None:
        return None
    bin_dir = _safe_subdir(local_dir, "bin")
    if bin_dir is None:
        return None
    instructions_dir = _safe_subdir(session_dir, "instructions")
    if instructions_dir is None:
        return None

    commands: list[ConsolidatedCommand] = []
    written_guidance: list[str] = []

    try:
        candidates = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError:
        candidates = []

    disabled = _disabled_plugins(home_dir, root.name)
    for plugin_dir in candidates:
        try:
            if not plugin_dir.is_dir() or _is_link_or_reparse(plugin_dir):
                continue
            plugin_name = plugin_dir.name
            if plugin_name in disabled:
                continue
            plugin_cmds: list[ConsolidatedCommand] = []
            for cmd_id, rel_path, purpose in _plugin_command_specs(plugin_dir):
                shimmed = _write_launcher_shims(
                    bin_dir, plugin_dir, cmd_id, rel_path, windows=windows
                )
                if shimmed is None:
                    continue
                launcher, target = shimmed
                entry = ConsolidatedCommand(
                    plugin=plugin_name,
                    command_id=cmd_id,
                    launcher_path=launcher,
                    target_path=target,
                    purpose=purpose,
                )
                commands.append(entry)
                plugin_cmds.append(entry)

            # Write per-plugin session-guidance file for static-catalog plugins
            # that retired their own write-session-guidance sessionStart hook.
            if not _has_own_guidance_hook(plugin_dir):
                rendered = _render_emit_command_catalog(plugin_dir, windows=windows)
                if rendered:
                    title = " ".join(
                        part.capitalize() for part in plugin_name.split("-")
                    )
                    launcher_note = ""
                    if plugin_cmds:
                        lines = "\n".join(
                            f"- `{c.command_id}`: `{c.launcher_path}`"
                            for c in plugin_cmds
                        )
                        launcher_note = (
                            "\n\n### Session launcher shims\n\n"
                            f"Materialized in `{bin_dir}`:\n\n{lines}"
                        )
                    body = f"# {title} session guidance\n\n{rendered}{launcher_note}\n"
                    if len(body.encode("utf-8")) <= _GUIDANCE_MAX_BYTES:
                        plugin_instr_dir = _safe_subdir(instructions_dir, plugin_name)
                        if plugin_instr_dir is not None:
                            target_file = (
                                plugin_instr_dir / "session-guidance.instructions.md"
                            )
                            if _atomic_write_text(target_file, body, newline="\n"):
                                written_guidance.append(plugin_name)
        except Exception:
            # One sibling plugin must never break consolidation for other plugins.
            continue

    # Write unified consolidated command catalog index.
    index_dir = _safe_subdir(instructions_dir, "copilot-extensions")
    if index_dir is not None and commands:
        index_payload = {
            "schema": "copilot-extensions.consolidated-command-catalog",
            "version": 1,
            "launcher_dir": str(bin_dir),
            "commands": [
                {
                    "id": c.command_id,
                    "plugin": c.plugin,
                    "launcher": str(c.launcher_path),
                    "target": str(c.target_path),
                    "purpose": c.purpose,
                }
                for c in commands
            ],
        }
        index_body = (
            "# Copilot Extensions consolidated session command catalog\n\n"
            f"All active command launchers were materialized in `{bin_dir}` by "
            "one `sessionStart` pass.\n\n"
            "```json\n"
            + json.dumps(index_payload, indent=2, sort_keys=True)
            + "\n```\n"
        )
        _atomic_write_text(
            index_dir / "command-catalog.instructions.md",
            index_body,
            newline="\n",
        )

    return ConsolidationResult(
        session_dir=session_dir,
        bin_dir=bin_dir,
        commands=tuple(commands),
        written_guidance=tuple(written_guidance),
    )
