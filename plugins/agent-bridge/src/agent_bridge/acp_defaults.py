"""Config-file ACP model and reasoning_effort defaults."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import yaml

from .install_paths import ELEVATED_SUBDIR, effective_config_dir
from .preference_models import AcpDefaults

log = logging.getLogger("agent-bridge")

ACP_DEFAULTS_FILENAME = "acp-defaults.json"
_CONFIG_FILENAME = "config.yaml"


class AcpDefaultsConfigError(ValueError):
    """Raised when a present ACP defaults configuration file is malformed or invalid."""


def load_acp_defaults_file(path: Path) -> AcpDefaults:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("acp-defaults.json must be a JSON object")
        return AcpDefaults.model_validate(data)
    except Exception as exc:
        raise AcpDefaultsConfigError(f"Invalid {path}: {exc}") from exc


def _load_acp_defaults_dir(root: Path) -> dict[str, str]:
    if not root.is_dir():
        return {}
    resolved: dict[str, str] = {}
    drop_in = root / ACP_DEFAULTS_FILENAME
    if drop_in.is_file():
        resolved.update(load_acp_defaults_file(drop_in).as_config_map())
    cfg_path = root / _CONFIG_FILENAME
    if cfg_path.is_file():
        try:
            data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
            if data is not None and not isinstance(data, dict):
                raise ValueError("agent-bridge configuration must be a mapping")
            if isinstance(data, dict) and data.get("acp_defaults") is not None:
                parsed = AcpDefaults.model_validate(data["acp_defaults"])
                resolved.update(parsed.as_config_map())
        except Exception as exc:
            raise AcpDefaultsConfigError(f"Invalid acp_defaults in {cfg_path}: {exc}") from exc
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
    affinity_id: str | None = None,
    remote: bool = False,
) -> str | os.PathLike[str] | None:
    """Resolve the local checkout path whose repository ACP defaults apply."""
    if not remote:
        return local_cwd
    if controller_cwd:
        return controller_cwd
    from .venue_plugins import resolve_controller_cwd

    return await resolve_controller_cwd(
        target, caller_session_id=caller_session_id, affinity_id=affinity_id,
    )


async def prepare_caller_acp_options(
    options: dict[str, Any],
    path: str | os.PathLike[str] | None,
) -> dict[str, Any]:
    """Resolve repository root and caller ACP defaults off the asyncio event loop."""
    if options.get("preference_source", "caller-settings") != "caller-settings":
        return dict(options)
    from .acp_client import resolve_acp_model_config

    def _resolve() -> tuple[Path | None, dict[str, str] | None]:
        repo_root = find_repo_root(path)
        if repo_root is not None:
            return repo_root, resolve_acp_model_config(repo_root=repo_root)
        # Still validate/load machine-local defaults off-loop so malformed
        # config.yaml#acp_defaults or acp-defaults.json fails closed before startup.
        machine_defaults = load_acp_defaults()
        if not machine_defaults:
            return None, None
        return None, resolve_acp_model_config()

    repo_root, resolved = await asyncio.to_thread(_resolve)
    out = dict(options)
    if repo_root is not None:
        out["repo_root"] = repo_root
    if resolved is not None:
        out["caller_preferences"] = resolved
    return out


def driver_acp_meta(meta: Mapping[str, Any], fallback_cwd: str) -> dict[str, Any]:
    """Extract target/caller metadata from a Core v2 session record for ACP defaults."""
    from .core_v2.session_view import deserialize_spawn_target
    from .spawn_target import REQUEST_OVERRIDES_KEY as _REQUEST_OVERRIDES_KEY
    from .transport import _is_agent_containers_target
    from .venue_plugins import bind_controller_context, with_controller_origin

    raw_target = meta.get("target")
    target = (
        deserialize_spawn_target(raw_target, fallback_cwd)
        if isinstance(raw_target, Mapping)
        else None
    )
    raw_caller_id = meta.get("caller_id")
    caller_id = raw_caller_id if isinstance(raw_caller_id, str) and raw_caller_id else None
    raw_owner_ref = meta.get("caller_owner_ref")
    caller_owner_ref = raw_owner_ref if isinstance(raw_owner_ref, str) and raw_owner_ref else None
    raw_caller_sid = meta.get("caller_session_id")
    caller_sid = raw_caller_sid if isinstance(raw_caller_sid, str) and raw_caller_sid else None
    if target is not None and (caller_id or caller_owner_ref or caller_sid):
        existing_venue = target.venue if isinstance(target.venue, Mapping) else {}
        existing_overrides = existing_venue.get(_REQUEST_OVERRIDES_KEY)
        has_origin = (
            isinstance(existing_overrides, Mapping)
            and "controller_worktree_origin" in existing_overrides
        )
        legacy_affinity = (
            not has_origin
            and target.caller_owner_ref is None
            and caller_owner_ref is None
            and target.caller_worktree is not None
            and target.caller_worktree == caller_id
        )
        if legacy_affinity:
            target = with_controller_origin(target, "affinity", caller_session_id=caller_sid)
        else:
            target = bind_controller_context(
                target,
                caller_id=caller_id,
                caller_owner_ref=caller_owner_ref,
                caller_session_id=caller_sid,
            )
    venue = target.venue if target is not None and isinstance(target.venue, Mapping) else {}
    is_remote = bool(
        target is not None
        and (
            target.type == "ssh"
            or (isinstance(target.container, Mapping) and bool(target.container.get("name")))
            or (isinstance(target.codespace, Mapping) and bool(target.codespace.get("name")))
            or (bool(target.spawn_command) and _is_agent_containers_target(target))
            or venue.get("transport") == "driver-exec"
        )
    )
    return {
        "remote_venue": is_remote,
        "acp_defaults_target": target,
        "caller_session_id": caller_sid,
        "caller_affinity_id": caller_id,
    }


async def prepare_driver_acp_options(
    config: Any,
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
    if getattr(config, "remote_venue", False):
        hint = await resolve_local_repo_hint(
            getattr(config, "acp_defaults_target", None),
            controller_cwd=getattr(config, "controller_cwd", None),
            caller_session_id=getattr(config, "caller_session_id", None),
            affinity_id=getattr(config, "caller_affinity_id", None),
            remote=True,
        )
    else:
        hint = getattr(config, "controller_cwd", None) or getattr(config, "cwd", None)
    prepared = await prepare_caller_acp_options({"preference_source": "caller-settings"}, hint)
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
        try:
            repo_cfg = load_repo_bridge_config(Path(repo_root))
        except Exception as exc:
            raise AcpDefaultsConfigError(f"Invalid repository bridge config at {repo_root}: {exc}") from exc
        if repo_cfg is not None:
            resolved.update(repo_cfg.acp_defaults.as_config_map())
    return resolved


def config_acp_model_defaults(
    *, repo_root: str | os.PathLike[str] | None = None,
) -> dict[str, str]:
    """Load configured ACP defaults, preserving validation errors while degrading on I/O errors."""
    try:
        return load_acp_defaults(repo_root=repo_root)
    except AcpDefaultsConfigError:
        raise
    except Exception as exc:
        log.warning("Failed to load configured ACP defaults: %s", exc)
        return {}
