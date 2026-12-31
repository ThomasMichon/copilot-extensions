"""Pure capability metadata for the receiving service incarnation."""

from __future__ import annotations

import os
from typing import Any

from . import cache_warm_selection
from .cache_observation_contract import describe
from .service_diagnostics import DIAGNOSTICS_VERSION


def generation_health(
    vault: Any, version: str, runtime_generation: str, protocol: int, handoff_versions: list[int],
) -> dict[str, Any]:
    return {
        "ok": True,
        "pid": os.getpid(),
        "version": version,
        "runtime_generation": runtime_generation,
        "generation_protocol": protocol,
        "cache_observation": describe(vault._cache_observation_receiver),
        **cache_warm_selection.capabilities(),
        "accepting_work": vault._runtime_can_work,
        "serving_context": getattr(vault, "_serving_context", {"state": "unverified"}),
        "diagnostics_versions": (
            [DIAGNOSTICS_VERSION] if getattr(vault, "_diagnostics", None) is not None else []
        ),
        "key_attachment_import_versions": (
            [1] if callable(getattr(vault.cli, "import_attachment_create_only", None)) else []
        ),
        "key_attachment_import_owner": vault._attachment_import_owner,
        "key_attachment_export_versions": (
            [1] if callable(getattr(vault.cli, "export_attachment_bounded", None)) else []
        ),
        "key_attachment_export_owner": vault._attachment_import_owner,
        "auth_handoff_versions": handoff_versions,
        "auth_handoff_receiver": (
            vault._generation.handoff_advertisement()
            if getattr(vault, "_generation", None) is not None else None
        ),
        "auth_handoff": (
            vault._generation.handoff_result
            if getattr(vault, "_generation", None) is not None else "not-requested"
        ),
        "predecessor_retirement": (
            vault._generation.predecessor_retirement
            if getattr(vault, "_generation", None) is not None else "not-requested"
        ),
        "writer_predecessor_retirement": (
            vault._generation.writer_predecessor_retirement
            if getattr(vault, "_generation", None) is not None else "not-requested"
        ),
    }
