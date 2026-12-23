"""Bind Source coordinator reconciliation to a stable, observed route."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from zdd import routing

from . import config
from .windows_coordinator_owner import CoordinatorTokenContextError


def reconcile_options(
    cfg: config.Config, route: Path, *, token: str | None, environment: dict[str, str],
    timeout: float, admitted_table: dict[str, Any] | None,
) -> dict[str, Any]:
    from .coordinator_observation import observe
    from .source_start import require_selected_generation

    expected_table = routing.read_table(route, strict=True) or {}
    if admitted_table is not None and expected_table != admitted_table:
        raise CoordinatorTokenContextError("coordinator route changed after Windows token admission")

    def observe_route() -> dict[str, Any]:
        return observe(
            cfg, route, run_dir=config.run_dir(), token=token,
            environment=environment, timeout=timeout, require_behavior=False,
        )

    observe_route()
    if (routing.read_table(route, strict=True) or {}) != expected_table:
        raise RuntimeError("coordinator preflight route changed")

    def confirm_inactive(_table: dict[str, Any]) -> bool:
        return observe_route() == {"state": "inactive", "generation": None}

    return {
        "verify_selected": require_selected_generation, "start_if_missing": False,
        "confirm_inactive": confirm_inactive, "expected_table": expected_table,
    }
