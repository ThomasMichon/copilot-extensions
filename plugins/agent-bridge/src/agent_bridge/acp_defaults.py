"""Config-file ACP model and reasoning_effort defaults."""

from __future__ import annotations

import json
import logging
import os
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
