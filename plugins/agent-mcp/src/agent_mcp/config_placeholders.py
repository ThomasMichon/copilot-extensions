"""Detect unrendered setup template placeholders in bridge command declarations."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .config import BridgeConfig

_BARE_PLACEHOLDER = re.compile(r"^<[a-zA-Z][a-zA-Z0-9_-]*>$")
_FLAG_PLACEHOLDER = re.compile(r"^--?[a-zA-Z0-9][a-zA-Z0-9_-]*=(<[a-zA-Z][a-zA-Z0-9_-]*>)$")


def find_unrendered_placeholders(argv: Sequence[str]) -> list[str]:
    """Return distinct unrendered ``<placeholder>`` tokens in argv order."""
    found: list[str] = []
    seen: set[str] = set()
    for token in argv:
        if _BARE_PLACEHOLDER.fullmatch(token):
            placeholder = token
        else:
            match = _FLAG_PLACEHOLDER.fullmatch(token)
            placeholder = match.group(1) if match else ""
        if placeholder and placeholder not in seen:
            seen.add(placeholder)
            found.append(placeholder)
    return found


def _check_argv(field: str, argv: Sequence[str]) -> str | None:
    found = find_unrendered_placeholders(argv)
    if not found:
        return None
    joined = ", ".join(found)
    return (
        f"{field} contains unrendered template placeholder(s): {joined}; "
        "run the bridge's explicit setup/install flow to render the bridge configuration"
    )


def validate_command_placeholders(cfg: BridgeConfig) -> list[str]:
    """Reject unrendered template placeholders in server, auth, and url_secret commands."""
    errors: list[str] = []
    if cfg.server.type == "stdio":
        if cfg.server.command:
            error = _check_argv("server.command", cfg.server.command)
            if error:
                errors.append(error)
        if cfg.server.npm_args:
            error = _check_argv("server.args", cfg.server.npm_args)
            if error:
                errors.append(error)
    for idx, spec in enumerate(cfg.auths):
        label = "auth" if len(cfg.auths) == 1 else f"auth[{idx}]"
        if spec.normalized_kind == "command":
            for attr in ("command", "repair"):
                argv: Sequence[str] = getattr(spec, attr)
                if argv:
                    error = _check_argv(f"{label}.{attr}", argv)
                    if error:
                        errors.append(error)
    for name, spec in cfg.server.url_secrets.items():
        if spec.normalized_kind == "command":
            for attr in ("command", "repair"):
                argv = getattr(spec, attr)
                if argv:
                    error = _check_argv(f"server.url_secrets['{name}'].{attr}", argv)
                    if error:
                        errors.append(error)
    return errors
