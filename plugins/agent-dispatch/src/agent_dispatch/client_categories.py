"""Capability-honest category requests across coordinator version skew."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

import httpx

from .task_categories import category_value
from .client_errors import DispatchError, DispatchUpgradeRequired
from .client_standing import standing_support
from .queue_standing_schema import LEGACY_CLAIM_FENCE, STANDING_KIND

_STANDING_FENCE = json.loads(LEGACY_CLAIM_FENCE)
Json = dict[str, Any]
TaskRows = list[Json]


def _legacy_standing(task: Json) -> bool:
    """Older coordinators omit ``kind`` but still serialize the claim fence."""
    return bool(task.get("kind", "finite") == STANDING_KIND or task.get("requires") == _STANDING_FENCE)


def require_endpoint_categories(endpoint: str, *, token: str | None = None) -> None:
    import os
    from .client import DispatchClient

    with DispatchClient(
        endpoint, token=token or os.environ.get("AGENT_DISPATCH_TOKEN"), timeout=3
    ) as client:
        client.require_task_categories()


class CategoryClientMixin:
    if TYPE_CHECKING:
        _http: httpx.Client
        health: Callable[[], Json]
        require_standing_charters: Callable[..., Json]
        _unwrap: Callable[[httpx.Response], Any]
        _control_headers: Callable[[], dict[str, str]]

    def require_task_categories(self) -> None:
        if self.health().get("task_categories") != 1:
            raise DispatchUpgradeRequired(
                "coordinator lacks task category filtering/classification"
            )

    def list(self, **params: Any) -> TaskRows:
        if params.get("dedup_key") is not None:
            conflicts = [
                key
                for key, value in params.items()
                if key not in {"repo", "dedup_key"}
                and value is not None
                and not (key == "sweep" and value is False)
            ]
            if conflicts:
                raise DispatchError(
                    400, f"dedup_key lookup cannot combine selectors: {conflicts}"
                )
            return self.lookup_dedup(params["dedup_key"], repo=params.get("repo"))
        if params.get("category") is not None:
            category_value(params["category"], selection=True)
            self.require_task_categories()
        legacy_finite = False
        if params.get("standing_parent_id") is not None or params.get("kind") == "standing-charter":
            # Older coordinators silently ignore unknown query parameters.
            self.require_standing_charters()
        elif params.get("kind") == "finite" and standing_support(self.health()) is None:
            # A rolled-back coordinator ignores the selector yet still reads
            # retained standing rows, so exclude them by their claim fence.
            legacy_finite = True
            params = {**params, "kind": None}
        clean = {k: v for k, v in params.items() if v is not None}
        tasks = cast(TaskRows, self._unwrap(self._http.get("/tasks", params=clean)))
        if not legacy_finite:
            return tasks
        finite = [task for task in tasks if not _legacy_standing(task)]
        if tasks and not finite and len(tasks) >= (200 if params.get("limit") is None else params["limit"]):
            # Draining visible finite rows reveals older ones; a full page of
            # standing rows never drains and would hide finite work forever.
            raise DispatchUpgradeRequired(
                "coordinator cannot exclude standing charters before its list limit"
            )
        return finite

    def lookup_dedup(self, dedup_key: str, *, repo: str | None) -> TaskRows:
        """Read [] or the exact key's current create-dedup occupant in one repo."""
        if not isinstance(repo, str) or not repo.strip():
            raise DispatchError(400, "dedup lookup requires a non-empty repo lane")
        if not isinstance(dedup_key, str) or not dedup_key.strip():
            raise DispatchError(400, "dedup lookup requires a non-empty dedup_key")
        if self.health().get("exact_dedup_lookup") != 1:
            raise DispatchUpgradeRequired("coordinator lacks exact repo-scoped dedup lookup")
        return cast(TaskRows, self._unwrap(
            self._http.get("/tasks", params={"repo": repo, "dedup_key": dedup_key})
        ))

    def find(
        self,
        query: str,
        *,
        repo: str | None = None,
        limit: int = 50,
        category: str | None = None,
    ) -> TaskRows:
        return self.list(q=query, repo=repo, limit=limit, category=category)

    def sweep(
        self,
        *,
        repo: str | None = None,
        limit: int = 500,
        category: str | None = None,
    ) -> TaskRows:
        return self.list(sweep=True, repo=repo, limit=limit, category=category)

    def create(self, title: str, **kwargs: Any) -> Json:
        from .task_execution import execution_mode
        mode = execution_mode(kwargs.pop("execution_mode", "legacy"))
        if mode != "legacy":
            if self.health().get("task_execution_intent") != 1:
                raise DispatchUpgradeRequired("coordinator lacks durable task execution intent")
            kwargs["execution_mode"] = mode
        category = kwargs.pop("category", "work")
        category_value(category)
        if category == "maintenance":
            self.require_task_categories()
            kwargs["category"] = category
        if kwargs.get("standing_parent_id") is None:
            kwargs.pop("standing_parent_id", None)
        else:
            self.require_standing_charters()
        # Omitted/work requests retain the old wire shape for older peers.
        track_digest = bool(kwargs.pop("track_candidate_digest", False))
        if track_digest:
            kwargs["track_candidate_digest"] = True
        else:
            kwargs.pop("candidate_observation_key", None)
        try:
            return cast(
                Json, self._unwrap(self._http.post("/tasks", json={"title": title, **kwargs}))
            )
        except DispatchError as exc:
            if (
                track_digest
                and exc.status_code == 422
                and (
                    "track_candidate_digest" in str(exc.detail)
                    or "candidate_observation_key" in str(exc.detail)
                )
            ):
                raise DispatchUpgradeRequired(
                    "coordinator lacks emitter update-steering candidate tracking"
                ) from exc
            raise

    def classify_maintenance(self, **body: Any) -> Json:
        self.require_task_categories()
        return cast(Json, self._unwrap(
            self._http.post(
                "/task-categories/classify",
                json=body,
                headers=self._control_headers(),
            ))
        )
