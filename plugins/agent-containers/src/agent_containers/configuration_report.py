"""Resolve the admitted native configuration report for the selected repository."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from configuration_context import (
    context_from_owner,
    context_matches_repository,
    delivered_context,
    read_owner_context,
)
from configuration_layers import ConfigurationError

from . import _peer_launch


def read_configuration_report(
    own: Mapping[str, str] | None, root: Path,
) -> dict[str, Any] | None:
    delivered = delivered_context(repository_root=root if own is None else None)
    if delivered is not None:
        context = context_from_owner(delivered)
        if own is not None and context["installation_cell"] != str(own["cellRoot"]):
            raise ConfigurationError(
                "container configuration belongs to another installation cell",
            )
        if context_matches_repository(context, root):
            return delivered
    if own is None:
        return None
    peer_root = Path(own["cellRoot"]) / "plugins" / "agent-worktrees"
    try:
        peer_root.lstat()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise ConfigurationError(
            "optional Worktrees installation could not be inspected",
        ) from error
    prefix = _peer_launch.launch_prefix(
        "agent-containers", Path(own["pluginRoot"]),
        os.environ[_peer_launch.CONTEXT_ENV], "agent-worktrees",
    )
    report = read_owner_context(prefix, str(root))
    if (
        report is not None
        and context_from_owner(report)["installation_cell"] != str(own["cellRoot"])
    ):
        raise ConfigurationError("container configuration belongs to another installation cell")
    return report
