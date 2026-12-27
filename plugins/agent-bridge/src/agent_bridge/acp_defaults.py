"""Config-file ACP model and reasoning_effort defaults."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from .install_paths import ELEVATED_SUBDIR, effective_config_dir
from .preference_models import AcpDefaults

log = logging.getLogger("agent-bridge")

ACP_DEFAULTS_FILENAME = "acp-defaults.json"
_CONFIG_FILENAME = "config.yaml"


def load_acp_defaults_file(path: Path) -> AcpDefaults:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("acp-defaults.json must be a JSON object")
    return AcpDefaults.model_validate(data)


def _load_acp_defaults_dir(root: Path) -> dict[str, str]:
    if not root.is_dir():
        return {}
    resolved: dict[str, str] = {}
    drop_in = root / ACP_DEFAULTS_FILENAME
    if drop_in.is_file():
        resolved.update(load_acp_defaults_file(drop_in).as_config_map())
    cfg_path = root / _CONFIG_FILENAME
    if cfg_path.is_file():
        data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("acp_defaults") is not None:
            parsed = AcpDefaults.model_validate(data["acp_defaults"])
            resolved.update(parsed.as_config_map())
    return resolved


def find_repo_root(path: str | os.PathLike[str] | None) -> Path | None:
    """Find the nearest git repository root containing ``path`` without spawning git."""
    if not path:
        return None
    candidate = Path(path).expanduser()
    if not candidate.exists():
        return None
    current = candidate if candidate.is_dir() else candidate.parent
    for parent in (current, *current.parents):
        if (parent / ".git").exists():
            return parent
    return None


def with_repo_root(options: dict[str, Any], path: str | os.PathLike[str] | None) -> dict[str, Any]:
    """Return a copy of client preference kwargs annotated with ``repo_root`` if found."""
    repo_root = find_repo_root(path)
    return {**options, "repo_root": repo_root} if repo_root is not None else dict(options)


async def resolve_local_repo_hint(
    target: Any,
    *,
    local_cwd: str | os.PathLike[str] | None = None,
    controller_cwd: str | os.PathLike[str] | None = None,
    caller_session_id: str | None = None,
    remote: bool = False,
) -> str | os.PathLike[str] | None:
    """Resolve the local checkout path whose repository ACP defaults apply."""
    if not remote:
        return local_cwd
    if controller_cwd:
        return controller_cwd
    from .venue_plugins import resolve_controller_cwd

    return await resolve_controller_cwd(target, caller_session_id=caller_session_id)


async def prepare_caller_acp_options(
    options: dict[str, Any],
    path: str | os.PathLike[str] | None,
) -> dict[str, Any]:
    """Resolve repository root and caller ACP defaults off the asyncio event loop."""
    if options.get("preference_source", "caller-settings") != "caller-settings":
        return dict(options)
    from .acp_client import resolve_acp_model_config

    def _resolve() -> tuple[Path | None, dict[str, str]]:
        repo_root = find_repo_root(path)
        if repo_root is None:
            return None, {}
        return repo_root, resolve_acp_model_config(repo_root=repo_root)

    repo_root, resolved = await asyncio.to_thread(_resolve)
    if repo_root is None:
        return dict(options)
    return {**options, "repo_root": repo_root, "caller_preferences": resolved}


async def prepare_driver_acp_options(
    cwd: str | os.PathLike[str] | None,
    factory: Callable[..., Any],
) -> dict[str, Any]:
    """Prepare off-loop ``repo_root`` / ``caller_preferences`` kwargs accepted by ``factory``."""
    try:
        params = inspect.signature(factory).parameters
    except (TypeError, ValueError):
        return {}
    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    wants_repo = has_var_kw or "repo_root" in params
    wants_prefs = has_var_kw or "caller_preferences" in params
    if not wants_repo and not wants_prefs:
        return {}
    prepared = await prepare_caller_acp_options({"preference_source": "caller-settings"}, cwd)
    out: dict[str, Any] = {}
    if wants_repo and "repo_root" in prepared:
        out["repo_root"] = prepared["repo_root"]
    if wants_prefs and "caller_preferences" in prepared:
        out["caller_preferences"] = prepared["caller_preferences"]
    return out


def load_acp_defaults(*, repo_root: str | os.PathLike[str] | None = None) -> dict[str, str]:
    """Load configured ACP model/effort defaults from config files.

    Precedence (lowest to highest):
      1. Machine-local ``<config_dir>/acp-defaults.json`` (e.g., managed drop-in)
      2. Machine-local ``<config_dir>/config.yaml`` (``acp_defaults``)
      3. In-repo ``.copilot-extensions/agent-bridge/config.yaml`` (or legacy
         ``.agent-bridge/config.yaml``) ``acp_defaults`` when ``repo_root`` is
         provided

    An elevated sub-daemon (``<primary>/elevated``) inherits defaults from its
    primary install directory unless overridden in its own config directory.
    """
    from .config import load_repo_bridge_config

    active = effective_config_dir()
    roots: list[Path] = []
    if active.name.casefold() == ELEVATED_SUBDIR and active.parent != active:
        roots.append(active.parent)
    roots.append(active)
    resolved: dict[str, str] = {}
    for root in roots:
        resolved.update(_load_acp_defaults_dir(root))
    if repo_root is not None:
        repo_cfg = load_repo_bridge_config(Path(repo_root))
        if repo_cfg is not None:
            resolved.update(repo_cfg.acp_defaults.as_config_map())
    return resolved


def config_acp_model_defaults(
    *, repo_root: str | os.PathLike[str] | None = None,
) -> dict[str, str]:
    """Degrade-safe wrapper for caller-settings ACP default loading."""
    try:
        return load_acp_defaults(repo_root=repo_root)
    except Exception as exc:
        log.warning("Failed to load configured ACP defaults: %s", exc)
        return {}
