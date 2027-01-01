"""Non-waking ``session-host-ssh`` endpoint refresh for trusted containers.

Refreshes the Windows loopback SSH broker and rendered OpenSSH config for a
running, identity-verified trusted container without waking stopped containers,
staging secret launch environments, or deploying shims.
"""

from __future__ import annotations

import argparse
import json
import re
from dataclasses import asdict
from typing import Any

from .session_host_context import resolve_context
from .ssh_transport import refresh_ssh_config

__all__ = ["run"]

_FULL_ID = re.compile(r"^[0-9a-fA-F]{64}$")
_ID_PREFIX = re.compile(r"^[0-9a-fA-F]{12,64}$")
_HOST_ALIAS_SUFFIX = re.compile(r"-([0-9a-fA-F]{12})$")


def _validate_pins(
    *,
    expected_instance: str | None,
    expected_prefix: str | None,
    host_alias: str | None,
) -> tuple[str | None, str | None]:
    """Validate and cross-check caller-supplied identity pins fail-closed."""
    norm_instance: str | None = None
    norm_prefix: str | None = None
    if expected_instance is not None:
        if not _FULL_ID.fullmatch(expected_instance):
            raise ValueError("--expected-instance must be a full 64-hex container id")
        norm_instance = expected_instance.lower()
    if expected_prefix is not None:
        if not _ID_PREFIX.fullmatch(expected_prefix):
            raise ValueError(
                "--expected-container-id-prefix must be 12 to 64 hex characters"
            )
        norm_prefix = expected_prefix.lower()
    if norm_instance is not None and norm_prefix is not None:
        if not norm_instance.startswith(norm_prefix):
            raise RuntimeError(
                "Conflicting container identity pins: --expected-instance and "
                "--expected-container-id-prefix disagree"
            )
    if host_alias is not None:
        match = _HOST_ALIAS_SUFFIX.search(host_alias)
        if not match:
            raise ValueError(
                "--host-alias must end with a 12-hex container identity suffix"
            )
        alias_prefix = match.group(1).lower()
        if norm_instance is not None and not norm_instance.startswith(alias_prefix):
            raise RuntimeError(
                "Conflicting container identity pins: --expected-instance and "
                "--host-alias disagree"
            )
        if norm_prefix is not None and not norm_prefix.startswith(alias_prefix):
            raise RuntimeError(
                "Conflicting container identity pins: "
                "--expected-container-id-prefix and --host-alias disagree"
            )
        if norm_prefix is None and norm_instance is None:
            norm_prefix = alias_prefix
    return norm_instance, norm_prefix


def run(args: argparse.Namespace, drivers: Any, config: Any) -> int:
    """Refresh and emit JSON SSH coordinates for one running trusted container."""
    expected_instance, expected_prefix = _validate_pins(
        expected_instance=getattr(args, "expected_instance", None),
        expected_prefix=getattr(args, "expected_container_id_prefix", None),
        host_alias=getattr(args, "host_alias", None),
    )
    expected_runtime = getattr(args, "expected_runtime", None)
    context = resolve_context(args.name, config, expected_instance)
    if expected_runtime is not None:
        actual_runtime = drivers.runtime_identity(args.name)
        if actual_runtime != expected_runtime:
            raise RuntimeError(
                f"Container '{args.name}' runtime identity changed "
                f"(expected={expected_runtime!r}, actual={actual_runtime!r})"
            )
    actual_id = (context.instance_id or "").lower()
    if not _FULL_ID.fullmatch(actual_id):
        raise RuntimeError(
            f"Container '{args.name}' returned an invalid container identity"
        )
    if expected_prefix is not None and not actual_id.startswith(expected_prefix):
        raise RuntimeError(
            f"Container '{args.name}' identity '{actual_id[:12]}' does not match "
            f"expected prefix '{expected_prefix}'"
        )
    # Pin all execution and broker dials to the immutable container handle/ID
    # while preserving the recorded HostKeyAlias/profile filename when supplied.
    ssh_config = refresh_ssh_config(
        context.target,
        actual_id,
        context.user,
        profile_name=(context.target if expected_instance else args.name),
        expected_host_alias=getattr(args, "host_alias", None),
    )
    print(json.dumps({
        "name": args.name,
        "container_id": actual_id,
        "user": context.user,
        "ssh": asdict(ssh_config),
    }))
    return 0
