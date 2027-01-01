"""Negotiate configured routing with the exact engine selected for execution."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def require_context(
    project: str | None, arguments: list[str], command: list[str],
    environment: Mapping[str, str],
    *, inventory: Mapping[str, Any] | None = None,
) -> None:
    if arguments[:1] != ["update"] or "--auth-report" in arguments:
        return
    needs_toolchain = bool(environment.get("COPILOT_EXTENSIONS_TOOLCHAIN_REQUEST"))
    needs_promoted = bool(environment.get("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT"))
    if not needs_toolchain and not needs_promoted:
        return
    from . import engine_client
    from .runtime_source_prepare import _preparation_heartbeat

    if needs_toolchain and (
        environment["COPILOT_EXTENSIONS_TOOLCHAIN_REQUEST"] != "1"
        or not environment.get("COPILOT_EXTENSIONS_TOOLCHAIN_CONFIG")
    ):
        raise engine_client.EngineError("Unsupported or incomplete toolchain request context")
    if inventory is None:
        try:
            with _preparation_heartbeat("engine-context"):
                inventory = engine_client.run_json(
                    project, ["update", "--inventory", "--json"],
                    engine_command=command, environment=dict(environment),
                )
        except engine_client.EngineError as error:
            feature = (
                "toolchain request context v1" if needs_toolchain
                else "promoted-footprint request context v1"
            )
            raise engine_client.EngineError(
                f"Cannot establish {feature} support from the selected engine; "
                f"no update was run. Upgrade that engine through setup/recovery first. {error}"
            ) from error
    if needs_toolchain:
        capability = inventory.get("toolchain_request_context")
        if not isinstance(capability, dict) or (
            capability.get("schema") != "copilot-extensions.toolchain-request-context"
            or type(capability.get("version")) is not int or capability["version"] != 1
        ):
            raise engine_client.EngineError(
                "Selected engine lacks toolchain request context v1; no update was run. "
                "Upgrade that engine through setup/recovery first."
            )
    if needs_promoted:
        promoted_capability = inventory.get("promoted_footprint_request_context")
        if not isinstance(promoted_capability, dict) or (
            promoted_capability.get("schema") != "copilot-extensions.promoted-footprint-request-context"
            or type(promoted_capability.get("version")) is not int
            or promoted_capability["version"] != 1
        ):
            raise engine_client.EngineError(
                "Selected engine lacks promoted-footprint request context v1; no update was run. "
                "Upgrade that engine through setup/recovery first."
            )
