"""Apply a reviewed spoke stanza through the machine-local configuration owner."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml


def _read_stanza(source: Path, *, remove: bool = False) -> dict[str, Any]:
    from .federation_config import FederationSpokeConfig

    data = yaml.safe_load(source.read_bytes())
    if not isinstance(data, dict) or {"token", "token_env"} & data.keys():
        raise ValueError("the source must be a mapping without inline or environment credentials")
    cfg = FederationSpokeConfig.model_validate(data)
    if not cfg.is_active or not cfg.verify_tls:
        raise ValueError("a live spoke needs an explicit identity and verified TLS")
    if not cfg.spoke_id or cfg.spoke_id != cfg.spoke_id.strip():
        raise ValueError("a spoke ID must be nonempty and have no surrounding whitespace")
    if cfg.uses_gateway:
        if not remove:
            cfg.resolve_gateway_config()
        return cfg.model_dump(exclude_none=True)
    if not cfg.endpoint:
        raise ValueError("a live spoke needs an explicit endpoint or shared Gateway config")
    url = urlsplit(cfg.endpoint)
    if url.scheme not in {"https", "wss"} or url.username is not None or url.query or url.fragment:
        raise ValueError("the endpoint must be HTTPS/WSS without user info, query or fragment")
    argv = cfg.token_command
    if not isinstance(argv, list) or not argv or any(not part.strip() for part in argv):
        raise ValueError("the credential owner must be configured as a command argument list")
    return cfg.model_dump(exclude_none=True)


def update_federation(source: Path, *, remove: bool, apply: bool) -> str:
    from .config import CONFIG_FILENAME, config_dir, load_config
    from .config_write import atomic_write_config, config_file_lock
    from .federation_config import FederationSpokeConfig

    requested = _read_stanza(source, remove=remove)
    path = config_dir() / CONFIG_FILENAME
    with config_file_lock(path):
        before = path.read_bytes() if path.exists() else None
        data = yaml.safe_load(before) if before is not None else {}
        if data is None:
            data = {}
        if not isinstance(data, dict) or any(
            data.get(key) is not None for key in ("federated_endpoint", "hub")
        ):
            raise ValueError("the current config uses a different federation ownership shape")
        load_config(strict=True)
        current = data.get("federation")
        if current is not None:
            current = FederationSpokeConfig.model_validate(current).model_dump(exclude_none=True)
            if current != requested:
                raise ValueError("refusing to alter a different existing spoke")
        if remove:
            if current is None:
                return "unchanged"
            del data["federation"]
        else:
            if current is not None:
                return "unchanged"
            data["federation"] = requested
        if not apply:
            return "would-remove" if remove else "would-enroll"
        atomic_write_config(path, data, expected=before)
        return "removed" if remove else "enrolled"


def _run(args: argparse.Namespace) -> None:
    try:
        outcome = update_federation(args.file, remove=args.remove, apply=args.apply)
    except (OSError, ValueError, yaml.YAMLError):
        print(
            "Federation configuration refused: check the source and local config.",
            file=sys.stderr,
        )
        sys.exit(1)
    print(f"Federation configuration: {outcome} (no service restart).")


def register(config_sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = config_sub.add_parser(
        "federation", help="Preview or apply a reviewed machine-local spoke stanza",
    )
    parser.add_argument(
        "--file", type=Path, required=True, help="YAML spoke stanza without secret values",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="Persist instead of previewing")
    mode.add_argument("--dry-run", "-n", dest="apply", action="store_false", help="Preview only")
    parser.set_defaults(apply=False)
    parser.add_argument("--remove", action="store_true", help="Remove only the matching stanza")
    parser.set_defaults(func=_run)
