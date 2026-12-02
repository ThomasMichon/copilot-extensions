"""Read-only diagnosis for a Copilot ACP ``session/new`` that waits on extension approval.

Copilot CLI can hold ``session/new`` indefinitely while a session-start
extension (``extensions/<e>/extension.mjs`` without ``extension.json``) waits
for an ``extension-launch`` approval that ACP never forwards to its client
(github/copilot-cli#5640). Saved repo-level approvals are honored, so the
diagnosis names the launch's session-start extensions that have none for the
worktree's main repo root. This module only reads files: it never grants an
approval, never writes ``permissions-config.json``, never disables a plugin.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

from plugin_resolve.payload import plugin_manifest
from plugin_resolve.registration import strict_json

log = logging.getLogger("agent-bridge")
ISSUE_URL = "https://github.com/github/copilot-cli/issues/5640"


def _read_json(path: Path) -> object:
    """Tolerate the ``//`` header that managed Copilot config files may carry."""
    try:
        return strict_json(path, jsonc_header=True)
    except (OSError, ValueError):
        return None


def _key(path: str | Path) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


def copilot_home(env: Mapping[str, str] | None = None) -> Path:
    home = (env or {}).get("COPILOT_HOME") or os.environ.get("COPILOT_HOME")
    return Path(home) if home else Path.home() / ".copilot"


def _launch_arguments(argv: Iterable[str]) -> list[str]:
    """The final launch argv plus Copilot args carried in a Worktrees native envelope."""
    args = list(argv)
    for index, arg in enumerate(args[:-1]):
        if arg.casefold() != "-nativeargumentsjson":
            continue
        try:
            envelope = json.loads(args[index + 1])
        except ValueError:
            continue
        native = envelope.get("args") if isinstance(envelope, dict) else None
        if isinstance(native, list):
            args.extend(value for value in native if isinstance(value, str))
    return args


def launch_plugin_dirs(argv: Iterable[str], home: Path, launch_dir: str | Path) -> list[Path]:
    """The launch plan's ``--plugin-dir`` values plus the user's enabled installed plugins.

    Relative values are resolved against the child's launch directory, as Copilot does.
    """
    dirs: list[Path] = []
    args = _launch_arguments(argv)
    for index, arg in enumerate(args):
        if arg == "--plugin-dir" and index + 1 < len(args):
            dirs.append(Path(launch_dir) / args[index + 1])
        elif arg.startswith("--plugin-dir="):
            dirs.append(Path(launch_dir) / arg.split("=", 1)[1])
    config = _read_json(home / "config.json")
    installed = config.get("installedPlugins") if isinstance(config, dict) else None
    for plugin in installed if isinstance(installed, list) else []:
        if isinstance(plugin, dict) and plugin.get("enabled") and isinstance(plugin.get("cache_path"), str):
            dirs.append(Path(plugin["cache_path"]))
    return dirs


def session_start_extensions(plugin_dirs: Iterable[Path]) -> list[str]:
    """``plugin:<plugin>:<extension>`` names of extensions without ``extension.json``."""
    names: list[str] = []
    for plugin_dir in plugin_dirs:
        try:
            plugin = plugin_manifest(plugin_dir).get("name")
        except (OSError, ValueError):
            plugin = None
        plugin = plugin if isinstance(plugin, str) and plugin else plugin_dir.name
        try:
            extensions = sorted(p for p in (plugin_dir / "extensions").iterdir() if p.is_dir())
        except OSError:
            continue
        for extension in extensions:
            if (extension / "extension.mjs").is_file() and not (extension / "extension.json").exists():
                name = f"plugin:{plugin}:{extension.name}"
                if name not in names:
                    names.append(name)
    return names


def main_repo_root(cwd: str | Path) -> Path | None:
    """The main checkout of ``cwd``'s repository: the parent of its git common dir."""
    for folder in [Path(cwd), *Path(cwd).parents]:
        dot_git = folder / ".git"
        if dot_git.is_dir():
            return folder
        if not dot_git.is_file():
            continue
        try:
            line = dot_git.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if not line.startswith("gitdir:"):
            return None
        git_dir = folder / line[len("gitdir:"):].strip()
        common = git_dir
        try:
            common = git_dir / (git_dir / "commondir").read_text(encoding="utf-8").strip()
        except OSError:
            pass
        return Path(os.path.normpath(common)).parent
    return None


def approved_extensions(home: Path, root: Path) -> set[str]:
    config = _read_json(home / "permissions-config.json")
    locations = config.get("locations") if isinstance(config, dict) else None
    approved: set[str] = set()
    for location, entry in locations.items() if isinstance(locations, dict) else []:
        if _key(location) != _key(root) or not isinstance(entry, dict):
            continue
        for approval in entry.get("tool_approvals") or []:
            if isinstance(approval, dict) and approval.get("kind") == "extension-launch":
                approved.add(str(approval.get("extensionName")))
    return approved


def diagnose(
    argv: Iterable[str], cwd: str | Path, env: Mapping[str, str] | None = None,
    launch_dir: str | Path | None = None,
) -> str | None:
    """A user-facing probable cause, or ``None`` when every extension is approved."""
    root = main_repo_root(cwd)
    if root is None:
        return None
    home = copilot_home(env)
    approved = approved_extensions(home, root)
    missing = [
        name for name in session_start_extensions(launch_plugin_dirs(argv, home, launch_dir or cwd))
        if name not in approved
    ]
    if not missing:
        return None
    return (
        "Probable cause: Copilot is waiting for approval to launch session-start "
        f"extension(s) {', '.join(missing)} in repo {root}; ACP sessions cannot show "
        f"that prompt ({ISSUE_URL}). Remedy: as this same user, open an interactive "
        f"Copilot session in {root} and approve launching these extensions for this "
        "location once. agent-bridge never grants these approvals."
    )


async def notify_after(
    delay: float, probe: Callable[[], str | None], publish: Callable[[str], None],
) -> None:
    """Publish ``probe()`` (a diagnosis) once ``session/new`` has waited ``delay`` seconds."""
    if delay <= 0:
        return
    await asyncio.sleep(delay)
    try:
        message = await asyncio.to_thread(probe)
    except Exception:
        log.debug("Extension approval diagnosis failed", exc_info=True)
        return
    if message:
        log.warning("ACP session/new still waiting after %.0fs. %s", delay, message)
        publish(message)
