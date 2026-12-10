"""Retain a keyed local launch plan across the pre-effect registration boundary."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from repository_policy import AgentHostingError

from .placement_admission import PlacementAdmissionError
from .transport import SpawnTarget


async def resolve_local_launch(
    target: SpawnTarget,
    *,
    session_id: str = "",
    before_plugin_preparation: Any = None,
) -> tuple[list[str], str | None, dict[str, str]]:
    """Use the transport owner's current resolver across both preparation paths."""
    from .transport import resolve_local_launch as resolve

    if before_plugin_preparation is not None:
        return await resolve(
            target,
            session_id=session_id,
            before_plugin_preparation=before_plugin_preparation,
        )
    return await resolve(target, session_id=session_id)


class LocalLaunchPreparationError(RuntimeError):
    """Local resolution failed before session registration or native launch."""


@dataclass(frozen=True)
class PreparedLocalLaunch:
    session_id: str
    target_json: str
    args: tuple[str, ...]
    cwd: str | None
    environment: dict[str, str]

    def resolve(
        self, target: SpawnTarget, session_id: str,
    ) -> tuple[list[str], str | None, dict[str, str]]:
        if self.session_id != session_id or self.target_json != target.to_json():
            raise ValueError("prepared local launch identity changed")
        from .hosting_policy import require_path_hosting

        require_path_hosting(self.cwd)
        return list(self.args), self.cwd, dict(self.environment)


async def prepare(
    target: SpawnTarget,
    session_id: str,
    *,
    before_plugin_preparation: Any = None,
) -> PreparedLocalLaunch:
    try:
        args, cwd, environment = await resolve_local_launch(
            target,
            session_id=session_id,
            before_plugin_preparation=before_plugin_preparation,
        )
    except (AgentHostingError, PlacementAdmissionError):
        raise
    except Exception as exc:
        raise LocalLaunchPreparationError(f"Local launch preparation failed: {exc}") from exc
    return PreparedLocalLaunch(
        session_id, target.to_json(), tuple(args), cwd, dict(environment),
    )
