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
    import inspect

    from .transport import resolve_local_launch as resolve

    if before_plugin_preparation is not None:
        try:
            sig = inspect.signature(resolve)
            accepts_hook = (
                "before_plugin_preparation" in sig.parameters
                or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            )
        except (TypeError, ValueError):
            accepts_hook = False
        if accepts_hook:
            return await resolve(
                target,
                session_id=session_id,
                before_plugin_preparation=before_plugin_preparation,
            )
        args, cwd, environment = await resolve(target, session_id=session_id)
        if callable(before_plugin_preparation):
            hook_res = before_plugin_preparation(target, cwd)
            if inspect.isawaitable(hook_res):
                await hook_res
        return args, cwd, environment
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
    import inspect

    try:
        try:
            sig = inspect.signature(resolve_local_launch)
            accepts_hook = (
                "before_plugin_preparation" in sig.parameters
                or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            )
        except (TypeError, ValueError):
            accepts_hook = False
        if accepts_hook:
            args, cwd, environment = await resolve_local_launch(
                target,
                session_id=session_id,
                before_plugin_preparation=before_plugin_preparation,
            )
        else:
            args, cwd, environment = await resolve_local_launch(
                target,
                session_id=session_id,
            )
            if callable(before_plugin_preparation):
                hook_res = before_plugin_preparation(target, cwd)
                if inspect.isawaitable(hook_res):
                    await hook_res
    except (AgentHostingError, PlacementAdmissionError):
        raise
    except Exception as exc:
        raise LocalLaunchPreparationError(f"Local launch preparation failed: {exc}") from exc
    return PreparedLocalLaunch(
        session_id, target.to_json(), tuple(args), cwd, dict(environment),
    )
