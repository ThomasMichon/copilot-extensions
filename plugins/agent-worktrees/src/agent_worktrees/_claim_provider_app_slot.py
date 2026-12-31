"""Direct standalone app-slot invocation helper for claim-provider callbacks."""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from . import app_footprint
from .claim_kinds_registry import PLUGINS_ROOT_ENV

if TYPE_CHECKING:
    from .claim_providers import ClaimProviderManifest

_APP_SLOT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_APP_SLOT_VERSION_RE = re.compile(r"^[0-9][0-9A-Za-z._+-]*\Z")
_APP_SLOT_ROOT_ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]*\Z")
_APP_SLOT_ENV_SCRUB = (
    "UV_PROJECT",
    "UV_PROJECT_ENVIRONMENT",
    "UV_NO_SYNC",
    "UV_NO_PROJECT",
    "UV_WORKING_DIR",
    "UV_FROZEN",
    "UV_NO_CACHE",
    "UV_LINK_MODE",
    "PYTHONPATH",
    "PYTHONHOME",
    "VIRTUAL_ENV",
    "PYTHONPYCACHEPREFIX",
    "__PYVENV_LAUNCHER__",
    "UV_PYTHON",
    "UV_PYTHON_PREFERENCE",
    "UV_MANAGED_PYTHON",
    "UV_NO_MANAGED_PYTHON",
)


def _is_reparse(info: os.stat_result) -> bool:
    return bool(
        getattr(info, "st_file_attributes", 0) & 0x400 or getattr(info, "st_reparse_tag", 0)
    )


def _is_ordinary_path(path: Path, *, directory: bool) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    return expected(info.st_mode) and not stat.S_ISLNK(info.st_mode) and not _is_reparse(info)


def _same_trimmed_path(left: str, right: str) -> bool:
    a = left.rstrip("\\/")
    b = right.rstrip("\\/")
    return a.casefold() == b.casefold() if os.name == "nt" else a == b


def resolve_app_slot_launch(
    provider: ClaimProviderManifest,
    command: tuple[str, ...],
    callback_args: tuple[str, ...],
    *,
    plugin_id: str,
    cmd_name: str,
    peer_env_fn: Callable[[], dict[str, str] | None],
) -> tuple[tuple[str, ...], dict[str, str]] | None:
    """Resolve a claim provider's standalone app-slot Python invocation directly.

    Mirrors the app-route fast path in generated payload shims when both
    agent-worktrees and the contributing plugin are running from the standalone
    ``<suite>/apps/<plugin>`` footprint, bypassing the Windows
    ``cmd -> where pwsh -> pwsh -> .ps1 -> .ps1 -> python`` shell chain.
    Returns ``None`` on any mismatch, override, or non-ordinary path so the
    caller cleanly falls back to the verified payload binstub.
    """
    if not provider.allow_app_slot or os.environ.get(PLUGINS_ROOT_ENV):
        return None
    try:
        app = app_footprint.current()
    except (OSError, ValueError):
        return None
    if app is None:
        return None

    home_raw = os.environ.get("USERPROFILE" if os.name == "nt" else "HOME", "")
    agent_home = os.environ.get("AGENT_HOME", "")
    if agent_home and (not home_raw or not _same_trimmed_path(agent_home, home_raw)):
        return None

    suite = app.suite
    try:
        if (suite / "marketplaces").exists() or (suite / "marketplaces").is_symlink():
            return None
    except OSError:
        return None

    if not _APP_SLOT_NAME_RE.match(plugin_id) or plugin_id.endswith("."):
        return None
    if os.name == "nt" and cmd_name.casefold().endswith(".cmd"):
        cmd_stem = cmd_name[:-4]
    else:
        cmd_stem = cmd_name
    if not _APP_SLOT_NAME_RE.match(cmd_stem) or cmd_stem.endswith("."):
        return None

    apps_dir = suite / "apps"
    app_root = apps_dir / plugin_id
    if not _is_ordinary_path(apps_dir, directory=True) or not _is_ordinary_path(app_root, directory=True):
        return None

    if provider.plugin_root:
        try:
            payload_resolved = Path(provider.plugin_root).resolve(strict=True)
            apps_resolved = apps_dir.resolve(strict=True)
            if payload_resolved.is_relative_to(apps_resolved):
                return None
        except OSError:
            return None

    version_file = app_root / "current-version"
    if not _is_ordinary_path(version_file, directory=False):
        return None
    try:
        version = version_file.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeDecodeError):
        return None
    if not _APP_SLOT_VERSION_RE.match(version) or version.endswith("."):
        return None

    versions_dir = app_root / "versions"
    slot_dir = versions_dir / version
    venv_dir = slot_dir / ".venv"
    if (
        not _is_ordinary_path(versions_dir, directory=True)
        or not _is_ordinary_path(slot_dir, directory=True)
        or not _is_ordinary_path(venv_dir, directory=True)
    ):
        return None

    app_json_path = slot_dir / "application.json"
    uv_lock_path = slot_dir / "uv.lock"
    pyvenv_cfg_path = venv_dir / "pyvenv.cfg"
    entry_script = slot_dir / f"{cmd_stem}.py"
    if not all(
        _is_ordinary_path(path, directory=False)
        for path in (app_json_path, uv_lock_path, pyvenv_cfg_path, entry_script)
    ):
        return None

    python: Path | None = None
    for sub in ("Scripts/python.exe", "bin/python") if os.name == "nt" else ("bin/python", "Scripts/python.exe"):
        candidate = venv_dir / sub
        if (
            _is_ordinary_path(candidate.parent, directory=True)
            and _is_ordinary_path(candidate, directory=False)
            and (os.name == "nt" or os.access(candidate, os.X_OK))
        ):
            python = candidate
            break
    if python is None:
        return None
    if os.name == "nt" and len(str(python)) >= 250:
        return None

    try:
        canonical_root = app_root.resolve(strict=True)
        canonical_slot = slot_dir.resolve(strict=True)
        canonical_venv = venv_dir.resolve(strict=True)
        canonical_python = python.resolve(strict=True)
        canonical_entry = entry_script.resolve(strict=True)
        canonical_app_json = app_json_path.resolve(strict=True)
        canonical_slot.relative_to(canonical_root)
        canonical_venv.relative_to(canonical_slot)
        canonical_python.relative_to(canonical_venv)
        canonical_entry.relative_to(canonical_slot)
        canonical_app_json.relative_to(canonical_slot)
        meta = json.loads(canonical_app_json.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, json.JSONDecodeError, UnicodeDecodeError):
        return None

    if not isinstance(meta, dict) or meta.get("name") != plugin_id:
        return None
    commands = meta.get("commands")
    if not isinstance(commands, list) or cmd_stem not in commands:
        return None
    root_env = meta.get("root_environment")
    if root_env is not None:
        if not isinstance(root_env, str) or not _APP_SLOT_ROOT_ENV_RE.match(root_env):
            return None
        existing_root = os.environ.get(root_env, "")
        if existing_root and not _same_trimmed_path(existing_root, str(app_root)):
            return None

    cache_dir = app_root / "cache" / "python" / version
    cache_str = str(cache_dir)
    if os.name == "nt" and not cache_str.startswith("\\\\?\\"):
        cache_str = (
            "\\\\?\\UNC\\" + cache_str[2:] if cache_str.startswith("\\\\") else "\\\\?\\" + cache_str
        )
    pycache_args = ("-X", f"pycache_prefix={cache_str}")

    base_env = peer_env_fn()
    env = dict(os.environ) if base_env is None else base_env
    for key in _APP_SLOT_ENV_SCRUB:
        env.pop(key, None)
    env.pop(f"{plugin_id.upper().replace('-', '_')}_PAYLOAD_ROOT", None)
    env["PYTHONUTF8"] = "1"
    if root_env:
        env[root_env] = str(app_root)
    if provider.no_self_provision_env is not None:
        env[provider.no_self_provision_env] = "1"

    argv = (
        str(python),
        "-I",
        "-X",
        "utf8",
        *pycache_args,
        str(entry_script),
        *command[1:],
        *callback_args,
    )
    return argv, env
