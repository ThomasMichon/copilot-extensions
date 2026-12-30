"""Verification/event-note/run-waiter client methods for :class:`DispatchClient`."""

from __future__ import annotations

from typing import Any, TYPE_CHECKING

class VerificationClientMixin:
    """Coordinator calls for whole-goal verification and detached run waiters."""

    if TYPE_CHECKING:
        _http: Any
        _control_token: str | None

        def _unwrap(self, response: Any) -> dict[str, Any]: ...
        def _control_headers(self) -> dict[str, str]: ...

    def verify_submitted(self, task_id: str, *, evaluator_ref: str | None = None) -> dict[str, Any]:
        payload = None if evaluator_ref is None else {"evaluator_ref": evaluator_ref}
        return self._unwrap(self._http.post(f"/tasks/{task_id}/verify-submitted", json=payload))

    def append_event_note(self, task_id: str, *, sender: str, note: str) -> dict[str, Any]:
        headers = dict(self._control_headers())
        if self._control_token:
            from .control_token import scoped_control_token

            headers["X-Agent-Dispatch-Sender-Proof"] = scoped_control_token(
                self._control_token,
                f"event-note:{sender}",
            )
        return self._unwrap(
            self._http.post(
                f"/tasks/{task_id}/event-note",
                json={"sender": sender, "note": note},
                headers=headers,
            )
        )

    def prepare_run_waiter(
        self,
        task_id: str,
        *,
        worker_id: str,
        host: str,
        reason: str,
        resume_worktree: str,
        command: list[str],
        kind: str = "process",
        delegation: dict[str, Any] | None = None,
        release_exclusive: bool = False,
    ) -> dict[str, Any]:
        return self._unwrap(
            self._http.post(
                f"/tasks/{task_id}/run-waiter/register",
                json={
                    "worker_id": worker_id,
                    "host": host,
                    "reason": reason,
                    "resume_worktree": resume_worktree,
                    "command": command,
                    **({"kind": kind, "delegation": delegation} if kind != "process" else {}),
                    **({"release_exclusive": True} if release_exclusive else {}),
                },
            )
        )

    def arm_run_waiter(
        self,
        task_id: str,
        *,
        generation: int,
        pid: int,
        host: str,
        start_token: str,
    ) -> dict[str, Any]:
        return self._unwrap(
            self._http.post(
                f"/tasks/{task_id}/run-waiter/arm",
                json={
                    "generation": generation,
                    "pid": pid,
                    "host": host,
                    "start_token": start_token,
                },
            )
        )

    def finish_run_waiter(
        self,
        task_id: str,
        *,
        generation: int,
        pid: int,
        host: str,
        start_token: str,
        message: str,
    ) -> dict[str, Any]:
        return self._unwrap(
            self._http.post(
                f"/tasks/{task_id}/run-waiter/finish",
                json={
                    "generation": generation,
                    "pid": pid,
                    "host": host,
                    "start_token": start_token,
                    "message": message,
                },
            )
        )

    def abort_run_waiter(
        self,
        task_id: str,
        *,
        generation: int,
        message: str,
        wake: bool = True,
    ) -> dict[str, Any]:
        return self._unwrap(
            self._http.post(
                f"/tasks/{task_id}/run-waiter/abort",
                json={
                    "generation": generation,
                    "message": message,
                    "wake": wake,
                },
            )
        )

    def waiter_claim_status(self, task_id: str, generation: int) -> dict[str, Any]:
        return self._unwrap(
            self._http.get(f"/tasks/{task_id}/run-waiter/{int(generation)}/claim-status")
        )

    def delegated_preparation(self, task_id: str, preparation_id: str) -> dict[str, Any]:
        return self._unwrap(self._http.get(
            f"/tasks/{task_id}/run-waiter/preparation/{preparation_id}",
        ))

    def arm_delegated_waiter(self, task_id: str, *, generation: int, delegation: dict[str, Any]) -> dict[str, Any]:
        return self._unwrap(self._http.post(
            f"/tasks/{task_id}/run-waiter/arm",
            json={"kind": "delegated", "generation": generation, "delegation": delegation},
        ))

    def finish_delegated_waiter(self, task_id: str, *, generation: int, delegation: dict[str, Any],
                                event: dict[str, Any]) -> dict[str, Any]:
        return self._unwrap(self._http.post(
            f"/tasks/{task_id}/run-waiter/finish",
            json={"kind": "delegated", "generation": generation, "delegation": delegation, "event": event},
        ))
