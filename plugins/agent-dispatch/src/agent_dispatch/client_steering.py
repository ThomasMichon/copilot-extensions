"""Card/steer methods for :class:`DispatchClient`.

Split out of ``client.py`` to keep that module under its module-size cap
(same pattern as :mod:`agent_dispatch.client_suspend`) rather than grow an
already-baselined file.
"""

from __future__ import annotations

import time
import uuid
from typing import TYPE_CHECKING, Any, cast

import httpx

from .client_transport import default_idempotent_retries
from .client_errors import DispatchError, DispatchUpgradeRequired
from .client_steering_requests import PreparedSteeringClientMixin
from .steering import steer_request_fingerprint, steer_wake_message
from .steering_requests import validate_steering_scope


class SteeringClientMixin(PreparedSteeringClientMixin):
    """``card``/``steer`` methods, mixed into ``DispatchClient``.

    Relies on ``self._unwrap`` and ``self._http`` from the composing class.
    """

    if TYPE_CHECKING:
        _http: Any

        def _unwrap(self, response: Any) -> Any: ...
        def health(self) -> dict[str, Any]: ...

    def set_card(self, task_id: str, worker_id: str, *, card: dict[str, Any]) -> dict[str, Any]:
        """Attach a card to a held task (awaiting-steer if it carries a form)."""
        return cast(dict[str, Any], self._unwrap(
            self._http.post(
                f"/tasks/{task_id}/card",
                json={"worker_id": worker_id, "card": card},
            )
        ))

    def save_card_draft(
        self, task_id: str, *, fields: dict[str, Any], expected_revision: str | None = None,
        expected_draft_revision: str | None = None,
        expected_queue_id: str | None = None,
    ) -> dict[str, Any]:
        """Persist an operator's not-yet-submitted draft answer. Never touches
        ``awaiting_steer``/status -- the task stays blocked exactly as before,
        durably visible from any surface/machine via ``get``/``card show``."""
        if any(v is not None for v in (expected_revision, expected_draft_revision, expected_queue_id)):
            return self._guarded_card_draft(
                task_id, fields, expected_revision, expected_draft_revision,
                clear=False, expected_queue_id=expected_queue_id,
            )
        return cast(dict[str, Any], self._unwrap(
            self._http.post(
                f"/tasks/{task_id}/card-draft",
                json={"fields": fields},
            )
        ))

    def clear_card_draft(
        self, task_id: str, *, expected_revision: str | None = None,
        expected_draft_revision: str | None = None,
        expected_queue_id: str | None = None,
    ) -> dict[str, Any]:
        """Clear a task's saved draft. Never touches ``awaiting_steer``/status."""
        if any(v is not None for v in (expected_revision, expected_draft_revision, expected_queue_id)):
            return self._guarded_card_draft(
                task_id, {}, expected_revision, expected_draft_revision,
                clear=True, expected_queue_id=expected_queue_id,
            )
        return cast(dict[str, Any], self._unwrap(self._http.delete(f"/tasks/{task_id}/card-draft")))

    def _guarded_card_draft(
        self, task_id: str, fields: dict[str, Any], expected_revision: str | None,
        expected_draft_revision: str | None, *, clear: bool, expected_queue_id: str | None = None,
    ) -> dict[str, Any]:
        if not expected_revision or not expected_draft_revision:
            raise ValueError("both expected card and draft revisions are required")
        health = self.health()
        version = health.get("card_draft_cas")
        if type(version) is not int or version < 1:
            raise DispatchUpgradeRequired("coordinator lacks guarded card drafts")
        operation = "guarded-clear" if clear else "guarded"
        scope_body = {}
        if expected_queue_id is not None:
            version = health.get("card_draft_scope")
            if not expected_queue_id or type(version) is not int or version < 1:
                raise DispatchUpgradeRequired("coordinator lacks queue-bound card drafts")
            operation = "scoped-clear" if clear else "scoped"
            scope_body = {"expected_queue_id": expected_queue_id}
        try:
            result = self._unwrap(self._http.post(
                f"/tasks/{task_id}/card-draft/{operation}",
                json={
                    "fields": fields, "expected_revision": expected_revision,
                    "expected_draft_revision": expected_draft_revision,
                    **scope_body,
                },
            ))
        except DispatchError as exc:
            if exc.status_code in (404, 405) and exc.detail in ("Not Found", "Method Not Allowed"):
                raise DispatchUpgradeRequired("coordinator lacks guarded card drafts") from exc
            raise
        if (
            not isinstance(result, dict) or result.get("id") != task_id
            or result.get("steering_revision") != expected_revision
            or not isinstance(result.get("card_draft_revision"), str)
            or not result["card_draft_revision"]
            or "card_draft" not in result
            or (expected_queue_id is not None and (
                not isinstance(result.get("draft_scope"), dict)
                or result["draft_scope"].get("queue") != expected_queue_id
            ))
            or (clear and (
                result["card_draft"] is not None or result["card_draft_revision"] != "absent"
            ))
            or (not clear and (
                not isinstance(result.get("card_draft"), dict)
                or result["card_draft_revision"] in ("absent", expected_draft_revision)
                or result["card_draft"].get("fields") != fields
                or result["card_draft"].get("steering_revision") != expected_revision
            ))
        ):
            raise DispatchError(502, "no verifiable guarded draft acknowledgement; refresh before retrying")
        return result

    def _coordinator_supports_steer_idempotency_key(self) -> bool:
        """Whether this coordinator's ``/health`` advertises that it
        recognizes and dedups a repeated ``idempotency_key`` on
        ``/tasks/{id}/steer`` (see that route's ``SteerBody`` and
        ``coordinator_status.py``'s ``/health``). An older coordinator mid
        zero-downtime update simply ignores the unrecognized field and
        performs no dedup at all -- retrying an ambiguous timeout against one
        would append a second, duplicate answer, the exact failure this
        feature exists to prevent. A failed/unreachable health probe itself
        degrades to "unsupported" (never retry), the same conservative
        answer as a confirmed-old coordinator.
        """
        try:
            health = self.health()
        except Exception:  # noqa: BLE001 -- any failure here means "don't retry"
            return False
        return bool(health.get("steer_idempotency_key"))

    def steer(
        self,
        task_id: str,
        *,
        fields: dict[str, Any],
        sender: str | None = None,
        wake: bool = True,
        message: str | None = None,
        expected_status: str | None = None,
        expected_revision: str | None = None,
        idempotency_key: str | None = None,
        expected_scope: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Submit an answer and ask the coordinator to resume the task owner.

        Generates (or reuses a caller-supplied) ``idempotency_key`` and
        retries a *timeout* (never a non-timeout error) up to
        :func:`default_idempotent_retries` times reusing the same key --
        see that function's docstring for why this is the one call where a
        plain read-timeout is safe to retry: the coordinator's own write is
        a single fast local transaction, but the full round trip can still
        exceed ``timeout`` under load even though the write already landed;
        the shared key lets the coordinator recognize a retry and return the
        already-committed result instead of submitting a second, duplicate
        answer.

        The first timeout lazily checks
        :meth:`_coordinator_supports_steer_idempotency_key` (once, not on
        every attempt) before committing to any retry at all -- an older
        coordinator that doesn't yet dedup on this key must never be
        retried, or the "ambiguous timeout" becomes a guaranteed duplicate.
        """
        guarded = expected_revision is not None
        if expected_scope is not None:
            expected_scope = validate_steering_scope(expected_scope)
            if not expected_revision or not expected_status or not idempotency_key:
                raise ValueError("scope-bound steering requires revision, status and request identity")
        if guarded:
            health = self._require_steering_acceptance()
            if expected_scope is not None:
                self._require_steering_request_context(health)
            message = steer_wake_message(task_id, message)
        key = idempotency_key or (
            "card:" + steer_request_fingerprint(
                fields=fields, sender=sender, wake_requested=wake, wake_message=message,
                expected_status=expected_status, expected_revision=expected_revision,
            ) if guarded else uuid.uuid4().hex
        )
        payload = {
            "fields": fields,
            "sender": sender,
            "wake": wake,
            "message": message,
            "expected_status": expected_status,
            "idempotency_key": key,
        }
        if guarded:
            payload["expected_revision"] = expected_revision
        path = f"/tasks/{task_id}/steer" + ("/guarded" if guarded else "")
        if expected_scope is not None:
            path = f"/tasks/{task_id}/steer/scoped"
            payload["expected_scope"] = expected_scope
        attempts = default_idempotent_retries() + 1
        delay = 0.1
        checked_capability = guarded
        for attempt in range(attempts):
            try:
                result = self._unwrap(self._http.post(path, json=payload))
                if expected_scope is not None and (
                    not isinstance(result, dict) or result.get("steering_scope") != expected_scope
                ):
                    raise DispatchError(502, "no verifiable steering scope acknowledgement")
                if guarded:
                    receipt = result.get("steer_receipt") if isinstance(result, dict) else None
                    accepted = self._steer_acceptance(receipt, task_id, key)
                    if (
                        accepted.get("steering_revision") != expected_revision
                        or accepted.get("request_fingerprint") != steer_request_fingerprint(
                            fields=fields, sender=sender, wake_requested=wake,
                            wake_message=message, expected_status=expected_status,
                            expected_revision=expected_revision,
                        )
                    ):
                        raise DispatchError(
                            502, f"no verifiable steering acceptance for request {key!r}; inspect its receipt",
                        )
                return cast(dict[str, Any], result)
            except DispatchError as exc:
                if guarded and exc.status_code in (404, 405) and exc.detail in (
                    "Not Found", "Method Not Allowed",
                ):
                    raise DispatchUpgradeRequired("coordinator lacks guarded steering acceptance") from exc
                raise
            except httpx.TimeoutException:
                if attempt == attempts - 1:
                    raise
                if not checked_capability:
                    checked_capability = True
                    if not self._coordinator_supports_steer_idempotency_key():
                        raise
                time.sleep(delay)
                delay = min(delay * 2, 1.0)
        raise AssertionError("unreachable")  # pragma: no cover

    def emitter_steer(
        self,
        task_id: str,
        *,
        fields: dict[str, Any],
        idempotency_key: str,
        candidate_digest: str,
        expected_candidate_digest: str,
        expected_repo: str,
        expected_source: str,
        expected_origin_ref: str,
        expected_dedup_key: str,
        sender: str | None = None,
        message: str | None = None,
        prompt: str | None = None,
        payload_inline: str | None = None,
        payload_ref: str | None = None,
        update_candidate_fields: bool = False,
    ) -> dict[str, Any]:
        """Submit a guarded, CAS-checked emitter update via ``POST /tasks/{id}/steer/emitter``."""
        payload: dict[str, Any] = {
            "fields": fields,
            "idempotency_key": idempotency_key,
            "candidate_digest": candidate_digest,
            "expected_candidate_digest": expected_candidate_digest,
            "expected_repo": expected_repo,
            "expected_source": expected_source,
            "expected_origin_ref": expected_origin_ref,
            "expected_dedup_key": expected_dedup_key,
            "sender": sender,
            "wake": True,
            "message": message,
            "prompt": prompt,
            "payload_inline": payload_inline,
            "payload_ref": payload_ref,
            "update_candidate_fields": update_candidate_fields,
        }
        path = f"/tasks/{task_id}/steer/emitter"
        attempts = default_idempotent_retries() + 1
        delay = 0.1
        for attempt in range(attempts):
            try:
                return cast(dict[str, Any], self._unwrap(self._http.post(path, json=payload)))
            except DispatchError as exc:
                if exc.status_code in (404, 405) and exc.detail in (
                    "Not Found", "Method Not Allowed",
                ):
                    raise DispatchUpgradeRequired(
                        "coordinator lacks emitter update-steering"
                    ) from exc
                raise
            except httpx.TimeoutException:
                if attempt == attempts - 1:
                    raise
                time.sleep(delay)
                delay = min(delay * 2, 1.0)
        raise AssertionError("unreachable")  # pragma: no cover

    def _require_steering_acceptance(self) -> dict[str, Any]:
        health = self.health()
        version = health.get("steering_acceptance")
        if type(version) is not int or version < 1:
            raise DispatchUpgradeRequired("coordinator lacks guarded steering acceptance")
        return health

    @staticmethod
    def _steer_acceptance(receipt: object, task_id: str, request_id: str) -> dict[str, Any]:
        accepted = receipt.get("acceptance") if isinstance(receipt, dict) else None
        wake = receipt.get("wake") if isinstance(receipt, dict) else None
        if not isinstance(accepted, dict) or (
            accepted.get("request_id") != request_id or accepted.get("task_id") != task_id
            or "wake_operation_id" not in accepted
            or (wake is not None and not isinstance(wake, dict))
            or (
                (wake.get("id") if isinstance(wake, dict) else None)
                != accepted.get("wake_operation_id")
            )
        ):
            raise DispatchError(
                502, f"no verifiable steering acceptance for request {request_id!r}; inspect its receipt",
            )
        return accepted

    def steer_receipt(
        self, task_id: str, request_id: str, *, expected_scope: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Inspect this exact request's acceptance, consumption and original wake."""
        health = self._require_steering_acceptance()
        path = f"/tasks/{task_id}/steer-receipt"
        params = {"request_id": request_id}
        if expected_scope is not None:
            expected_scope = validate_steering_scope(expected_scope)
            self._require_steering_request_context(health)
            path += "/scoped"
            params.update(expected_scope)
        receipt = self._unwrap(
            self._http.get(path, params=params)
        )
        if expected_scope is not None and (
            not isinstance(receipt, dict) or receipt.get("steering_scope") != expected_scope
        ):
            raise DispatchError(502, "no verifiable steering receipt scope")
        self._steer_acceptance(receipt, task_id, request_id)
        return cast(dict[str, Any], receipt)

    def steer_take(
        self, task_id: str, worker_id: str, *, all_pending: bool = False
    ) -> dict[str, Any]:
        """Consume the next pending steer (returns ``{task_id, steer}``; steer is
        the payload dict or ``None`` when the inbox is empty). With
        ``all_pending``, drains the inbox and returns ``{task_id, steers}``."""
        return cast(dict[str, Any], self._unwrap(
            self._http.post(
                f"/tasks/{task_id}/steer/take",
                json={
                    "worker_id": worker_id,
                    "all_pending": all_pending,
                },
            )
        ))

    def steer_log(self, task_id: str) -> list[dict[str, Any]]:
        """The full steer inbox for a task (oldest first)."""
        return cast(list[dict[str, Any]], self._unwrap(self._http.get(f"/tasks/{task_id}/steer-log")))
