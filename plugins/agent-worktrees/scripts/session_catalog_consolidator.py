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

import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_SESSION_IDENTIFIER = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,127})$")
_COMMAND_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_CMD_UNSAFE = frozenset('%"&|^<>\r\n')
_MAX_SCRIPT_BYTES = 64 * 1024
_GUIDANCE_MAX_BYTES = 8 * 1024
_OWNED_MANIFEST_NAME = ".owned-artifacts.json"
_MARKETPLACE_NAME = "copilot-extensions"
_DYNAMIC_GUIDANCE_PLUGINS: frozenset[str] = frozenset(
    {
        "agent-codespaces",
        "agent-dispatch",
        "agent-index",
        "agent-ssh",
        "ai-attribution",
        "budget-guidance",
        "context-handoff",
    }
)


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


def _plugin_command_specs(plugin_dir: Path) -> list[tuple[str, str, str, str]]:
    """Return ``(command_id, relative_path, purpose, windows_shim)`` specs from ``payload-invocation.json``."""
    manifest_path = _resolve_contained_file(plugin_dir, ("payload-invocation.json",))
    if manifest_path is None:
        return []
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []
    if not isinstance(raw, dict):
        return []
    raw_output_dir = raw.get("outputDir")
    output_dir = (
        raw_output_dir.replace("\\", "/").strip().strip("/")
        if isinstance(raw_output_dir, str) and raw_output_dir.strip()
        else "bin"
    )
    if not output_dir or any(part in ("", ".", "..") for part in output_dir.split("/")):
        output_dir = "bin"
    default_win_shim = str(raw.get("windowsCatalogShim") or "ps1").strip().lower()
    if default_win_shim not in ("cmd", "ps1"):
        default_win_shim = "ps1"
    specs: list[tuple[str, str, str, str]] = []
    if isinstance(raw.get("command"), str):
        cmd_id = raw["command"].strip()
        purpose = str(raw.get("purpose") or "").strip()
        if _COMMAND_NAME.fullmatch(cmd_id):
            specs.append((cmd_id, f"{output_dir}/{cmd_id}", purpose, default_win_shim))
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
            rel = str(item.get("relativePath") or f"{output_dir}/{cmd_id}").strip()
            purpose = str(item.get("purpose") or "").strip()
            item_shim = str(item.get("windowsCatalogShim") or default_win_shim).strip().lower()
            if item_shim not in ("cmd", "ps1"):
                item_shim = default_win_shim
            specs.append((cmd_id, rel, purpose, item_shim))
    return specs


def _has_own_guidance_hook(plugin_dir: Path) -> bool:
    hooks_path = _resolve_contained_file(plugin_dir, ("hooks.json",))
    if hooks_path is None:
        return False
    try:
        data = json.loads(hooks_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    hooks_obj = data.get("hooks")
    if not isinstance(hooks_obj, dict):
        return False
    session_start = hooks_obj.get("sessionStart")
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
    windows_shim: str = "ps1",
) -> tuple[Path, Path] | None:
    rel_parts = tuple(part for part in rel_path.replace("\\", "/").split("/") if part)
    if not rel_parts:
        return None
    if windows:
        ps1_parts = (*rel_parts[:-1], f"{rel_parts[-1]}.ps1")
        cmd_parts = (*rel_parts[:-1], f"{rel_parts[-1]}.cmd")
        ps1_target = _resolve_contained_file(plugin_dir, ps1_parts)
        cmd_target = _resolve_contained_file(plugin_dir, cmd_parts)
        ps1_pair: tuple[Path, Path] | None = None
        cmd_pair: tuple[Path, Path] | None = None
        if ps1_target is not None and "\r" not in str(ps1_target) and "\n" not in str(ps1_target):
            escaped = str(ps1_target).replace("'", "''")
            launcher = bin_dir / f"{cmd_id}.ps1"
            body = (
                "if ($MyInvocation.ExpectingInput -and $MyInvocation.Line) {\n"
                f"    (Get-Variable input -ValueOnly) | & '{escaped}' @args\n"
                "} else {\n"
                f"    & '{escaped}' @args\n"
                "}\n"
                "exit $LASTEXITCODE\n"
            )
            if _atomic_write_text(launcher, body, newline="\n"):
                ps1_pair = (launcher, ps1_target)
        if cmd_target is not None and not any(
            ch in str(cmd_target) for ch in _CMD_UNSAFE
        ):
            launcher_cmd = bin_dir / f"{cmd_id}.cmd"
            body_cmd = f'@echo off\r\ncall "{cmd_target}" %*\r\n'
            if _atomic_write_text(launcher_cmd, body_cmd, newline=""):
                cmd_pair = (launcher_cmd, cmd_target)
        if windows_shim == "cmd":
            return cmd_pair or ps1_pair
        return ps1_pair or cmd_pair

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


def _copilot_home(home_dir: Path) -> Path:
    env_home = os.environ.get("COPILOT_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser()
    return home_dir / ".copilot"


def _resolve_plugins_root(home_dir: Path, explicit_root: Path | None) -> Path | None:
    """Resolve the copilot-extensions marketplace root safely.

    Never walks ``Path.home()`` when running from deployed ``~/.agent-worktrees/bin/``
    and never scans the shared ``_direct`` cache.
    """
    if explicit_root is not None:
        return explicit_root if explicit_root.is_dir() and not _is_link_or_reparse(explicit_root) else None
    here = Path(__file__).resolve()
    if len(here.parents) >= 3:
        plugin_dir = here.parents[1]
        parent_root = here.parents[2]
        if (
            plugin_dir.name == "agent-worktrees"
            and parent_root.name != "_direct"
            and (plugin_dir / "plugin.json").is_file()
            and not _is_link_or_reparse(parent_root)
        ):
            return parent_root
    installed = _copilot_home(home_dir) / "installed-plugins" / _MARKETPLACE_NAME
    if installed.is_dir() and not _is_link_or_reparse(installed):
        return installed
    return None


def _declared_plugin_name(plugin_dir: Path) -> str | None:
    """Read declared plugin identity from ``plugin.json``, never guessing from folder names."""
    manifest = _resolve_contained_file(plugin_dir, ("plugin.json",))
    if manifest is None:
        return None
    try:
        raw = json.loads(manifest.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    name = raw.get("name")
    if not isinstance(name, str):
        return None
    stripped = name.strip()
    return stripped if _COMMAND_NAME.fullmatch(stripped) else None


_REPO_SETTINGS_RELS: tuple[tuple[str, ...], ...] = (
    (".claude", "settings.json"),
    (".claude", "settings.local.json"),
    (".github", "copilot", "settings.json"),
    (".github", "copilot", "settings.local.json"),
)


def _strip_leading_json_comments(text: str) -> str:
    lines = text.splitlines(keepends=True)
    idx = 0
    while idx < len(lines) and (not lines[idx].strip() or lines[idx].lstrip().startswith("//")):
        idx += 1
    return "".join(lines[idx:])


def _is_repo_trusted(copilot_home: Path, cwd: Path) -> bool:
    """Return True only when ``cwd`` is inside a folder trusted in Copilot ``config.json``."""
    config_path = copilot_home / "config.json"
    if not config_path.is_file() or _is_link_or_reparse(config_path):
        return False
    try:
        raw = json.loads(_strip_leading_json_comments(config_path.read_text(encoding="utf-8-sig")))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(raw, dict):
        return False
    folders: list[str] = []
    for key in ("trustedFolders", "trusted_folders"):
        value = raw.get(key)
        if isinstance(value, list):
            folders.extend(item for item in value if isinstance(item, str) and item.strip())
    if not folders:
        return False
    try:
        resolved_cwd = cwd.expanduser().resolve(strict=True)
    except OSError:
        return False
    for entry in folders:
        try:
            trusted = Path(entry).expanduser().resolve(strict=True)
            resolved_cwd.relative_to(trusted)
            return True
        except (OSError, ValueError):
            continue
    return False


def _activation_states(
    home_dir: Path,
    marketplace: str,
    *,
    cwd: Path | None = None,
) -> dict[str, bool]:
    """Resolve effective plugin enablement across user -> trusted repo settings.

    Honors supported source-qualified ``enabledPlugins`` entries
    (``{"<name>@<marketplace>": false}``) in the documented precedence order
    (user ``settings.json`` -> user ``settings.local.json`` -> trusted repo
    ``.claude/settings*.json`` -> trusted repo ``.github/copilot/settings*.json``).
    Unqualified keys identify built-in plugins and are ignored for marketplace
    siblings; untrusted repositories never override user activation.
    """
    copilot_home = _copilot_home(home_dir)
    settings_paths: list[Path] = [
        copilot_home / "settings.json",
        copilot_home / "settings.local.json",
    ]
    if (
        cwd is not None
        and cwd.is_dir()
        and not _is_link_or_reparse(cwd)
        and _is_repo_trusted(copilot_home, cwd)
    ):
        for rel_parts in _REPO_SETTINGS_RELS:
            settings_paths.append(cwd.joinpath(*rel_parts))

    states: dict[str, bool] = {}
    for settings_path in settings_paths:
        if not settings_path.is_file() or _is_link_or_reparse(settings_path):
            continue
        try:
            raw = json.loads(
                _strip_leading_json_comments(settings_path.read_text(encoding="utf-8-sig"))
            )
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(raw, dict):
            continue
        enabled_map = raw.get("enabledPlugins")
        if isinstance(enabled_map, dict):
            for key, value in enabled_map.items():
                if not isinstance(key, str) or not isinstance(value, bool):
                    continue
                if "@" not in key:
                    continue
                pname, mkt = key.split("@", 1)
                if mkt == marketplace or mkt == _MARKETPLACE_NAME:
                    states[pname] = value
    return states


def _file_sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _load_owned_artifacts(manifest_path: Path) -> dict[str, str]:
    """Return ``{rel_posix_path: sha256}`` for artifacts written by this consolidator."""
    if not manifest_path.is_file() or _is_link_or_reparse(manifest_path):
        return {}
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    if raw.get("version") == 2 and isinstance(raw.get("files"), dict):
        return {
            k: v
            for k, v in raw["files"].items()
            if isinstance(k, str) and k and isinstance(v, str) and v
        }
    return {}


def _safe_unlink_owned(
    session_dir: Path, rel_posix: str, expected_sha256: str
) -> None:
    """Unlink a previously owned file ONLY if its current content hash matches our receipt."""
    parts = tuple(p for p in rel_posix.split("/") if p)
    if not parts or any(p in (".", "..") for p in parts):
        return
    target = _resolve_contained_file(session_dir, parts)
    if target is None:
        return
    current = _file_sha256(target)
    if current is None or current != expected_sha256:
        return
    try:
        target.unlink(missing_ok=True)
    except OSError:
        pass


def _safe_copilot_dir(home_dir: Path) -> Path | None:
    override = os.environ.get("COPILOT_HOME", "").strip()
    if override and home_dir == Path.home():
        if not os.path.isabs(override):
            return None
        copilot_root = Path(override)
        cursor = copilot_root
        while True:
            if cursor.exists() and _is_link_or_reparse(cursor):
                return None
            if cursor.parent == cursor:
                break
            cursor = cursor.parent
        try:
            copilot_root.mkdir(parents=True, exist_ok=True)
        except OSError:
            return None
        if _is_link_or_reparse(copilot_root):
            return None
        try:
            return copilot_root.resolve(strict=True)
        except OSError:
            return None
    return _safe_subdir(home_dir, ".copilot")


def materialize_session_launchers_and_catalogs(
    session_id: str,
    *,
    home: Path | None = None,
    plugins_root: Path | None = None,
    cwd: Path | None = None,
    windows: bool | None = None,
    is_current_owner: Callable[[], bool] | None = None,
    mutation_lock: Callable[[], AbstractContextManager[object]] | None = None,
) -> ConsolidationResult | None:
    """Materialize ``$SESSION_STATE/.local/bin`` launchers and consolidated static catalogs."""
    if not isinstance(session_id, str) or not _SESSION_IDENTIFIER.fullmatch(session_id):
        return None
    owner_ok = is_current_owner or (lambda: True)
    lock_factory = mutation_lock or (lambda: nullcontext())
    with lock_factory():
        if not owner_ok():
            return None
    windows = os.name == "nt" if windows is None else windows
    home_dir = home or Path.home()
    root = _resolve_plugins_root(home_dir, plugins_root)
    if root is None:
        return None

    copilot_dir = _safe_copilot_dir(home_dir)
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

    index_dir = _safe_subdir(instructions_dir, _MARKETPLACE_NAME)
    manifest_path = (index_dir / _OWNED_MANIFEST_NAME) if index_dir is not None else None
    commands: list[ConsolidatedCommand] = []
    written_guidance: list[str] = []
    owned_digests: dict[str, str] = {}
    preempted = False

    def _record_owned(path: Path) -> None:
        """Record an artifact in memory AND persist incrementally into the receipt.

        Must be called while holding ``mutation_lock`` so a later launch can still
        discover and prune artifacts published before a mid-pass preemption.
        """
        try:
            rel = path.resolve(strict=True).relative_to(session_dir.resolve(strict=True))
            digest = _file_sha256(path)
            if digest is None:
                return
            rel_posix = rel.as_posix()
            owned_digests[rel_posix] = digest
            if manifest_path is not None:
                merged = _load_owned_artifacts(manifest_path)
                merged[rel_posix] = digest
                _atomic_write_text(
                    manifest_path,
                    json.dumps(
                        {"version": 2, "files": dict(sorted(merged.items()))},
                        separators=(",", ":"),
                    )
                    + "\n",
                    newline="\n",
                )
        except (OSError, ValueError):
            pass

    try:
        candidates = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError:
        candidates = []

    marketplace = root.name if root.name != "plugins" else _MARKETPLACE_NAME
    states = _activation_states(home_dir, marketplace, cwd=cwd)
    for plugin_dir in candidates:
        try:
            if not plugin_dir.is_dir() or _is_link_or_reparse(plugin_dir):
                continue
            plugin_name = _declared_plugin_name(plugin_dir)
            if plugin_name is None:
                continue
            # Treat missing activation as inactive so cached siblings enabled
            # only in another repository never get shims or run renderers here.
            if states.get(plugin_name) is not True:
                continue
            plugin_cmds: list[ConsolidatedCommand] = []
            for cmd_id, rel_path, purpose, windows_shim in _plugin_command_specs(plugin_dir):
                with lock_factory():
                    if not owner_ok():
                        preempted = True
                        break
                    shimmed = _write_launcher_shims(
                        bin_dir,
                        plugin_dir,
                        cmd_id,
                        rel_path,
                        windows=windows,
                        windows_shim=windows_shim,
                    )
                    if shimmed is not None:
                        launcher, target = shimmed
                        _record_owned(launcher)
                        if windows:
                            for ext in (".ps1", ".cmd"):
                                alt = bin_dir / f"{cmd_id}{ext}"
                                if alt.is_file():
                                    _record_owned(alt)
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
            if preempted:
                break

            # Under PATH-first guidance (default unless PATH_FIRST_GUIDANCE_GUID is
            # tripped), skip emitting the 7 static per-plugin session-command-catalog
            # files; `.local/bin` forwarders remain materialized above as a fallback.
            has_static_emitter = (
                plugin_name not in _DYNAMIC_GUIDANCE_PLUGINS
                and _resolve_contained_file(
                    plugin_dir, ("scripts", "emit_command_catalog.py")
                )
                is not None
            )
            pf_mod_path = Path(__file__).resolve().with_name("path_first_guidance.py")
            use_path_first = True
            if pf_mod_path.is_file():
                try:
                    pf_ns: dict[str, Any] = {"__file__": str(pf_mod_path)}
                    exec(
                        compile(pf_mod_path.read_text(encoding="utf-8"), str(pf_mod_path), "exec"),
                        pf_ns,
                    )
                    fn = pf_ns.get("path_first_enabled")
                    if callable(fn):
                        use_path_first = bool(fn(home=home_dir))
                except Exception:
                    use_path_first = True

            if not use_path_first and has_static_emitter and not _has_own_guidance_hook(plugin_dir):
                rendered = _render_emit_command_catalog(plugin_dir, windows=windows)
                title = " ".join(
                    part.capitalize() for part in plugin_name.split("-")
                )
                body: str
                if rendered:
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
                    candidate_body = f"# {title} session guidance\n\n{rendered}{launcher_note}\n"
                    if len(candidate_body.encode("utf-8")) <= _GUIDANCE_MAX_BYTES:
                        body = candidate_body
                    else:
                        body = (
                            f"# {title} session guidance\n\n"
                            "Command catalog unavailable for this session start "
                            "(rendered output exceeded the bounded file budget).\n"
                        )
                else:
                    body = (
                        f"# {title} session guidance\n\n"
                        "Command catalog unavailable for this session start "
                        "(catalog renderer produced no output).\n"
                    )
                with lock_factory():
                    if not owner_ok():
                        preempted = True
                        break
                    plugin_instr_dir = _safe_subdir(instructions_dir, plugin_name)
                    if plugin_instr_dir is not None:
                        target_file = (
                            plugin_instr_dir / "session-guidance.instructions.md"
                        )
                        if _atomic_write_text(target_file, body, newline="\n"):
                            _record_owned(target_file)
                            if rendered and len(body.encode("utf-8")) <= _GUIDANCE_MAX_BYTES:
                                written_guidance.append(plugin_name)
        except Exception:
            # One sibling plugin must never break consolidation for other plugins.
            continue

    if preempted:
        return None

    # Serialize index publication, stale-artifact reconciliation, and ownership
    # receipt update under the shared lock with launch-owner verification.
    if index_dir is not None and manifest_path is not None:
        index_file = index_dir / "command-catalog.instructions.md"
        index_body = ""
        pf_index_path = Path(__file__).resolve().with_name("path_first_guidance.py")
        index_path_first = True
        if pf_index_path.is_file():
            try:
                pf_idx_ns: dict[str, Any] = {"__file__": str(pf_index_path)}
                exec(
                    compile(pf_index_path.read_text(encoding="utf-8"), str(pf_index_path), "exec"),
                    pf_idx_ns,
                )
                idx_fn = pf_idx_ns.get("path_first_enabled")
                if callable(idx_fn):
                    index_path_first = bool(idx_fn(home=home_dir))
            except Exception:
                index_path_first = True

        if commands:
            index_payload: dict[str, object] = {
                "schema": "copilot-extensions.consolidated-command-catalog",
                "version": 1,
                "invocation": "path-first" if index_path_first else "session-launcher",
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
            lead = (
                "Invoke active suite commands directly on `PATH` (for example `agent-worktrees`, "
                "`<repo>`, `agent-bridge`, `agent-dispatch`, `agent-vault`, `agent-mcp`, "
                "`agent-ssh`, `agent-containers`, `agent-codespaces`, `agent-machines`, "
                f"`agent-logger`, `agent-pr`). Session forwarders in `{bin_dir}` remain "
                "available as a fallback when a minimal subprocess stripped user `PATH`. "
                "If a CLI prints `[CLI-UPDATED]` or `[CLI-RELEARN]`, adopt the canonical "
                "syntax it reports and continue."
                if index_path_first
                else (
                    f"All active command launchers were materialized in `{bin_dir}` by "
                    "one `sessionStart` pass."
                )
            )
            index_body = (
                "# Copilot Extensions consolidated session command catalog\n\n"
                f"{lead}\n\n"
                "```json\n"
                + json.dumps(index_payload, indent=2, sort_keys=True)
                + "\n```\n"
            )
        with lock_factory():
            if not owner_ok():
                return None
            if commands and index_body:
                if _atomic_write_text(index_file, index_body, newline="\n"):
                    _record_owned(index_file)
            previous_owned = _load_owned_artifacts(manifest_path)
            for stale_rel, expected_digest in previous_owned.items():
                if stale_rel not in owned_digests:
                    _safe_unlink_owned(session_dir, stale_rel, expected_digest)
            _atomic_write_text(
                manifest_path,
                json.dumps(
                    {"version": 2, "files": dict(sorted(owned_digests.items()))},
                    separators=(",", ":"),
                )
                + "\n",
                newline="\n",
            )

    return ConsolidationResult(
        session_dir=session_dir,
        bin_dir=bin_dir,
        commands=tuple(commands),
        written_guidance=tuple(written_guidance),
    )


def consolidate_for_launch(
    runtime: Any,
    target: Path,
    payload: dict[str, object],
    *,
    home: Path | None = None,
) -> ConsolidationResult | None:
    """Run consolidation guarded by ``hook_runtime`` launch-owner ordering and shared lock."""
    session_id = payload.get("sessionId")
    if not isinstance(session_id, str):
        return None
    incoming_owner = runtime._guidance_owner(runtime.guidance_marker(payload))
    if incoming_owner is None:
        return None

    def _still_owner() -> bool:
        existing = runtime.read_bounded_text(target, limit=16 * 1024)
        return existing is not None and bool(
            runtime._guidance_owner(existing) == incoming_owner
        )

    raw_cwd = payload.get("cwd")
    cwd_path = Path(raw_cwd) if isinstance(raw_cwd, str) and raw_cwd else None
    return materialize_session_launchers_and_catalogs(
        session_id,
        home=home,
        cwd=cwd_path,
        is_current_owner=_still_owner,
        mutation_lock=lambda: runtime._guidance_lock(target),
    )


def on_guidance_written(
    runtime: Any,
    target: Path,
    payload: dict[str, object],
    *,
    home: Path | None = None,
    claim_launch: bool,
) -> None:
    """Dispatch static consolidation on launch claim and dynamic guidance post-lifecycle."""
    if claim_launch:
        consolidate_for_launch(runtime, target, payload, home=home)
        return
    remaining = payload.get("_dynamicBudgetS")
    if not isinstance(remaining, (int, float)) or remaining < 1.5:
        return
    import importlib.util

    dyn_path = Path(__file__).resolve().with_name("session_dynamic_guidance.py")
    if not dyn_path.is_file():
        return
    spec = importlib.util.spec_from_file_location(
        "_agent_worktrees_hook_session_dynamic_guidance", dyn_path
    )
    if spec is None or spec.loader is None:
        return
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    runner = getattr(mod, "materialize_for_launch", None)
    if callable(runner):
        runner(
            runtime,
            target,
            payload,
            home=home,
            overall_deadline_s=float(remaining),
        )


