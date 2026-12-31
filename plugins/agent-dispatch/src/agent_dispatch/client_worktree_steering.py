"""HTTP client mixin for worktree-level steering card endpoints."""

from __future__ import annotations

import urllib.parse
from typing import Any, cast

from .client_errors import DispatchUpgradeRequired


class WorktreeSteeringClientMixin:
    """Client methods mapping 1:1 to ``/worktree-steers*`` coordinator routes."""

    def _ws_http(self) -> Any:
        return cast(Any, self)._http

    def _ws_unwrap(self, resp: Any) -> Any:
        return cast(Any, self)._unwrap(resp)

    def _require_worktree_steering(self, *, exact_take: bool = False) -> None:
        if not exact_take and getattr(self, "_ws_capability_verified", False):
            return
        health = cast(dict[str, Any], cast(Any, self).health())
        version = health.get("worktree_steering")
        if type(version) is not int or version < 1:
            raise DispatchUpgradeRequired(
                "coordinator lacks worktree-level steering support "
                "(requires health.worktree_steering >= 1); upgrade and restart the coordinator"
            )
        if exact_take:
            support = health.get("worktree_steering_exact_take")
            if type(support) is not int or support != 1:
                raise DispatchUpgradeRequired("coordinator lacks exact worktree steering take")
        cast(Any, self)._ws_capability_verified = True

    def list_worktree_steers(
        self,
        *,
        status: str | None = "awaiting_steer",
        machine: str | None = None,
        repo: str | None = None,
        worktree_id: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        self._require_worktree_steering()
        params: dict[str, Any] = {
            "status": "all" if status is None else status,
            "limit": limit,
        }
        if machine is not None:
            params["machine"] = machine
        if repo is not None:
            params["repo"] = repo
        if worktree_id is not None:
            params["worktree_id"] = worktree_id
        return cast(
            list[dict[str, Any]],
            self._ws_unwrap(self._ws_http().get("/worktree-steers", params=params)),
        )

    def get_worktree_steer(
        self,
        worktree_id: str,
        *,
        repo: str,
        machine: str,
        steer_id: str | None = None,
    ) -> dict[str, Any]:
        self._require_worktree_steering()
        encoded = urllib.parse.quote(worktree_id, safe="")
        params: dict[str, Any] = {"repo": repo, "machine": machine}
        if steer_id:
            params["steer_id"] = steer_id
        return cast(
            dict[str, Any],
            self._ws_unwrap(self._ws_http().get(f"/worktree-steers/{encoded}", params=params)),
        )

    def post_worktree_steer(
        self,
        worktree_id: str,
        *,
        repo: str,
        machine: str,
        card: dict[str, Any],
        posture: str = "suspended_idle",
        task_id: str | None = None,
        sender: str = "",
        supersede: bool = False,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        self._require_worktree_steering()
        encoded = urllib.parse.quote(worktree_id, safe="")
        body: dict[str, Any] = {
            "repo": repo,
            "card": card,
            "posture": posture,
            "machine": machine,
            "sender": sender,
            "supersede": supersede,
        }
        if task_id is not None:
            body["task_id"] = task_id
        if request_id is not None:
            body["request_id"] = request_id
        return cast(
            dict[str, Any],
            self._ws_unwrap(self._ws_http().post(f"/worktree-steers/{encoded}", json=body)),
        )

    def save_worktree_steer_draft(
        self,
        worktree_id: str,
        *,
        repo: str,
        machine: str,
        fields: dict[str, Any],
        expected_revision: str,
        expected_draft_revision: int,
    ) -> dict[str, Any]:
        self._require_worktree_steering()
        encoded = urllib.parse.quote(worktree_id, safe="")
        return cast(
            dict[str, Any],
            self._ws_unwrap(
                self._ws_http().put(
                    f"/worktree-steers/{encoded}/draft",
                    json={
                        "repo": repo,
                        "fields": fields,
                        "expected_revision": expected_revision,
                        "expected_draft_revision": expected_draft_revision,
                        "machine": machine,
                    },
                )
            ),
        )

    def clear_worktree_steer_draft(
        self,
        worktree_id: str,
        *,
        repo: str,
        machine: str,
        expected_revision: str,
        expected_draft_revision: int,
    ) -> dict[str, Any]:
        self._require_worktree_steering()
        encoded = urllib.parse.quote(worktree_id, safe="")
        return cast(
            dict[str, Any],
            self._ws_unwrap(
                self._ws_http().post(
                    f"/worktree-steers/{encoded}/draft/clear",
                    json={
                        "repo": repo,
                        "expected_revision": expected_revision,
                        "expected_draft_revision": expected_draft_revision,
                        "machine": machine,
                    },
                )
            ),
        )

    def submit_worktree_steer(
        self,
        worktree_id: str,
        *,
        repo: str,
        machine: str,
        fields: dict[str, Any],
        expected_revision: str,
        sender: str = "",
        request_id: str | None = None,
        wake: bool = True,
    ) -> dict[str, Any]:
        self._require_worktree_steering()
        encoded = urllib.parse.quote(worktree_id, safe="")
        body: dict[str, Any] = {
            "repo": repo,
            "fields": fields,
            "expected_revision": expected_revision,
            "machine": machine,
            "sender": sender,
            "wake": wake,
        }
        if request_id is not None:
            body["request_id"] = request_id
        return cast(
            dict[str, Any],
            self._ws_unwrap(
                self._ws_http().post(f"/worktree-steers/{encoded}/submit", json=body)
            ),
        )

    def take_worktree_steer(
        self,
        worktree_id: str,
        *,
        repo: str,
        machine: str,
        consumer: str = "",
        request_id: str | None = None,
        steer_id: str | None = None,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        exact = steer_id is not None or expected_revision is not None
        self._require_worktree_steering(exact_take=exact)
        encoded = urllib.parse.quote(worktree_id, safe="")
        body: dict[str, Any] = {"repo": repo, "machine": machine, "consumer": consumer}
        if request_id is not None:
            body["request_id"] = request_id
        if exact:
            body.update(steer_id=steer_id, expected_revision=expected_revision)
        return cast(
            dict[str, Any],
            self._ws_unwrap(
                self._ws_http().post(
                    f"/worktree-steers/{encoded}/take",
                    json=body,
                )
            ),
        )

    def withdraw_worktree_steer(
        self,
        worktree_id: str,
        *,
        repo: str,
        machine: str,
        expected_revision: str,
        reason: str = "",
        request_id: str | None = None,
    ) -> dict[str, Any]:
        self._require_worktree_steering()
        encoded = urllib.parse.quote(worktree_id, safe="")
        body: dict[str, Any] = {
            "repo": repo,
            "expected_revision": expected_revision,
            "machine": machine,
            "reason": reason,
        }
        if request_id is not None:
            body["request_id"] = request_id
        return cast(
            dict[str, Any],
            self._ws_unwrap(
                self._ws_http().post(f"/worktree-steers/{encoded}/withdraw", json=body)
            ),
        )
