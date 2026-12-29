"""Prepare a successor environment with an observation scoped to that handoff."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

from .windows_wsl_adapter import WslAdapterPoller


def prepare_handoff_environment(
    daemon: Any, root: Path, version: str, target: str | Path,
) -> tuple[dict[str, str], dict[str, str] | None]:
    from .config import load_config
    from .install_paths import SUPERVISOR_PROFILE_SOURCE_ENV, _get_env_key, successor_supervisor_environment
    from .registrar_discovery import _parse_env_file
    from .source_start import config_identity

    profile = getattr(daemon, "_master_profile", None)
    binding_env = profile.environment() if profile is not None else None
    values = getattr(profile, "next_profile_values", None) if profile is not None else None
    profile_name = profile.path.name if profile is not None else "supervisor.env"
    if profile is None:
        source_name = _get_env_key(os.environ, SUPERVISOR_PROFILE_SOURCE_ENV)
        if source_name:
            profile_name = source_name
            profile_path = root / source_name
            if profile_path.is_file():
                values = dict(_parse_env_file(profile_path, strict=True))
    profile_revision = hashlib.sha256(json.dumps((binding_env, values), sort_keys=True).encode()).hexdigest()
    selection = (root, version, Path(target), tuple(daemon._self_update_argv), profile_name, profile_revision)
    stored = getattr(daemon, "_source_bind_preparation", None)
    if stored is None or stored[0] != selection:
        next_poll = float(getattr(daemon, "self_update_poll_interval", 60.0))
        poll_slack = float(getattr(daemon, "poll_interval", 5.0))
        stored = (selection, WslAdapterPoller(max_age=next_poll + poll_slack + 2.0))
        daemon._source_bind_preparation = stored
    child_env = successor_supervisor_environment(
        root, load_config_fn=load_config, config_identity_fn=config_identity,
        profile_values=values, profile_name=profile_name, bind_poller=stored[1],
    )
    daemon._source_bind_preparation = None
    return child_env, binding_env
