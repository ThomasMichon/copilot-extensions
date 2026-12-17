"""Server-side ``/v1/subscriptions`` dynamic-subscription adapter for ``HttpMasterServer``.

Exposes bounded, authenticated registration, retirement, and listing of
temporary (``temp``), single-PR lifetime (``pr``), and whole-repo filter-intent
(``repo``) subscriptions over ``agent-pull-requests.dynamic-subscriptions/v1``.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from typing import Any

from agent_pull_requests.dynamic_subscriptions import (
    DynamicSubscriptionStore,
    subscription_lock_deadline,
)
from agent_pull_requests.dynamic_subscriptions_federation import (
    DYNAMIC_SUBSCRIPTIONS_OPERATIONS,
    DYNAMIC_SUBSCRIPTIONS_PROTOCOL,
    capability_advertisement,
    validate_ensure_request,
    validate_list_request,
    validate_retire_request,
)

_LOG = logging.getLogger(__name__)
SubscriptionChangeCallback = Callable[[str, dict[str, Any]], None]


class MasterSubscriptionsHandler:
    """Thread-safe server handler wrapping ``DynamicSubscriptionStore`` for ``HttpMasterServer``."""

    def __init__(
        self,
        namespace: str,
        store: DynamicSubscriptionStore,
        *,
        on_change: SubscriptionChangeCallback | None = None,
    ) -> None:
        self.namespace = namespace
        self.store = store
        self._on_change = on_change
        self._lock = threading.Lock()
        self._callback_slots = threading.BoundedSemaphore(4)

    def capability(self) -> dict[str, Any]:
        return capability_advertisement()

    def _envelope(self, result: dict[str, Any]) -> dict[str, Any]:
        return {
            "protocol": DYNAMIC_SUBSCRIPTIONS_PROTOCOL,
            "namespace": self.namespace,
            "result": result,
        }

    @contextmanager
    def _bounded_lock(self, deadline: float | None) -> Any:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self._lock.acquire(timeout=remaining):
                raise TimeoutError("subscription handler lock timed out")
        else:
            self._lock.acquire()
        try:
            with subscription_lock_deadline(deadline):
                yield
        finally:
            self._lock.release()

    def _notify_async(self, operation: str, result: dict[str, Any]) -> None:
        callback = self._on_change
        if callback is None:
            return
        if not self._callback_slots.acquire(blocking=False):
            _LOG.warning("subscription %s callback skipped: callback queue full", operation)
            return

        def _run() -> None:
            try:
                callback(operation, result)
            except Exception:
                _LOG.warning("subscription %s callback failed", operation, exc_info=True)
            finally:
                self._callback_slots.release()

        threading.Thread(target=_run, daemon=True).start()

    def _list_result(
        self, validated: dict[str, Any], *, deadline: float | None = None,
    ) -> dict[str, Any]:
        with self._bounded_lock(deadline):
            subs = self.store.list_subscriptions(
                scope=validated.get("scope"),
                perspective=validated.get("perspective"),
                repo=validated.get("repo"),
                protocol=validated.get("protocol"),
                api_base=validated.get("api_base"),
                include_retired=bool(validated.get("include_retired", False)),
            )
            active_pr = [
                {"repo": r, "number": n, "protocol": p, "api_base": a}
                for r, n, p, a in self.store.active_pr_targets()
            ]
            active_repo = self.store.active_repo_targets()
        return {
            "subscriptions": subs,
            "active_pr_targets": active_pr,
            "active_repo_targets": active_repo,
        }

    def handle_get_list(self, *, deadline: float | None = None) -> tuple[int, dict[str, Any]]:
        try:
            return 200, self._envelope(self._list_result({"include_retired": False}, deadline=deadline))
        except TimeoutError:
            return 503, {"error": "subscription_store_timeout"}
        except (OSError, ValueError, RuntimeError):
            return 503, {"error": "subscription_store_unavailable"}

    def handle_post(
        self, operation: str, body: object, *, deadline: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        if operation not in DYNAMIC_SUBSCRIPTIONS_OPERATIONS:
            return 405, {"error": "subscription_operation_refused"}
        if (
            not isinstance(body, dict)
            or set(body.keys()) != {"protocol", "namespace", "request"}
            or not isinstance(body["protocol"], str)
            or not isinstance(body["namespace"], str)
            or not isinstance(body["request"], dict)
        ):
            return 400, {"error": "invalid_subscription_request"}
        if body["protocol"] != DYNAMIC_SUBSCRIPTIONS_PROTOCOL or body["namespace"] != self.namespace:
            return 409, {"error": "subscription_binding_mismatch"}

        req = body["request"]
        if operation == "list":
            try:
                validated = validate_list_request(req)
            except ValueError:
                return 400, {"error": "invalid_subscription_request"}
            try:
                return 200, self._envelope(self._list_result(validated, deadline=deadline))
            except TimeoutError:
                return 503, {"error": "subscription_store_timeout"}
            except (OSError, RuntimeError):
                return 503, {"error": "subscription_store_unavailable"}

        if operation == "ensure":
            try:
                validated = validate_ensure_request(req)
            except ValueError:
                return 400, {"error": "invalid_subscription_request"}
            try:
                with self._bounded_lock(deadline):
                    result = self.store.ensure(
                        scope=validated["scope"],
                        repo=validated["repo"],
                        protocol=validated["protocol"],
                        perspective=validated["perspective"],
                        number=validated["number"],
                        api_base=validated["api_base"],
                        subscriber_id=validated["subscriber_id"],
                        filter_intent=validated.get("filter_intent"),
                        idle_ttl_seconds=validated["idle_ttl_seconds"],
                        max_staleness_seconds=validated["max_staleness_seconds"],
                        ttl_seconds=validated["ttl_seconds"],
                    )
            except ValueError:
                return 400, {"error": "invalid_subscription_request"}
            except TimeoutError:
                return 503, {"error": "subscription_store_timeout"}
            except RuntimeError:
                return 429, {"error": "subscription_limit_reached"}
            except OSError:
                return 503, {"error": "subscription_store_unavailable"}
            self._notify_async("ensure", result)
            return 200, self._envelope(result)

        # operation == "retire"
        try:
            validated = validate_retire_request(req)
        except ValueError:
            return 400, {"error": "invalid_subscription_request"}
        try:
            with self._bounded_lock(deadline):
                if "subscription_id" in validated:
                    cancelled = self.store.cancel(validated["subscription_id"])
                    retired = [cancelled] if cancelled is not None else []
                else:
                    retired = self.store.abandon_pr(
                        validated["repo"],
                        validated["number"],
                        protocol=validated.get("protocol"),
                        api_base=validated.get("api_base"),
                        perspective=validated.get("perspective"),
                    )
        except ValueError:
            return 400, {"error": "invalid_subscription_request"}
        except TimeoutError:
            return 503, {"error": "subscription_store_timeout"}
        except (OSError, RuntimeError):
            return 503, {"error": "subscription_store_unavailable"}
        result = {"retired": retired, "retired_count": len(retired)}
        if retired:
            self._notify_async("retire", result)
        return 200, self._envelope(result)
