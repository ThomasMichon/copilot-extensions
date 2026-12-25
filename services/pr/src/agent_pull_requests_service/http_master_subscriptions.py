"""Server-side ``/v1/subscriptions`` dynamic-subscription adapter for ``HttpMasterServer``.

Exposes bounded, authenticated registration, retirement, and listing of
temporary (``temp``), single-PR lifetime (``pr``), and whole-repo filter-intent
(``repo``) subscriptions over ``agent-pull-requests.dynamic-subscriptions/v1``.
"""

from __future__ import annotations

import json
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
    DEFAULT_LIST_LIMIT,
    DYNAMIC_SUBSCRIPTIONS_OPERATIONS,
    DYNAMIC_SUBSCRIPTIONS_PROTOCOL,
    MAX_LIST_PAGE_BYTES,
    capability_advertisement,
    validate_ensure_request,
    validate_list_request,
    validate_observe_request,
    validate_retire_request,
)
from agent_pull_requests.watch_contract import PRSnapshot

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
            all_subs = self.store.list_subscriptions(
                scope=validated.get("scope"),
                perspective=validated.get("perspective"),
                repo=validated.get("repo"),
                protocol=validated.get("protocol"),
                api_base=validated.get("api_base"),
                include_retired=bool(validated.get("include_retired", False)),
            )
        sub_id_filter = validated.get("subscription_id")
        if sub_id_filter is not None:
            all_subs = [s for s in all_subs if s.get("subscription_id") == sub_id_filter]

        total = len(all_subs)
        limit = int(validated.get("limit", DEFAULT_LIST_LIMIT))
        offset = int(validated.get("offset", 0))
        window = all_subs[offset : offset + limit]

        # Enforce a strict per-page byte budget so large admitted ledgers paginate cleanly
        # instead of exceeding the HTTP gateway's 1 MiB response ceiling.
        page: list[dict[str, Any]] = []
        used_bytes = 0
        for item in window:
            item_bytes = len(json.dumps(item, allow_nan=False, separators=(",", ":")).encode("utf-8"))
            if page and used_bytes + item_bytes > MAX_LIST_PAGE_BYTES:
                break
            page.append(item)
            used_bytes += item_bytes

        next_offset = offset + len(page)
        has_more = next_offset < total

        include_targets = bool(validated.get("include_targets", True))
        active_pr: list[dict[str, Any]] = []
        active_repo: list[dict[str, Any]] = []
        if include_targets:
            seen_pr: set[tuple[str, int, str, str]] = set()
            grouped_repo: dict[tuple[str, str, str], dict[str, Any]] = {}
            for sub in page:
                if sub.get("state") != "active":
                    continue
                repo_s = str(sub.get("repo") or "")
                proto_s = str(sub.get("protocol") or "")
                api_s = str(sub.get("api_base") or "")
                num = sub.get("number")
                if num is not None:
                    pr_key = (repo_s.casefold(), int(num), proto_s, api_s)
                    if pr_key not in seen_pr:
                        seen_pr.add(pr_key)
                        active_pr.append({
                            "repo": repo_s, "number": int(num), "protocol": proto_s, "api_base": api_s,
                        })
                elif sub.get("scope") in {"repo", "temp"}:
                    r_key = (repo_s.casefold(), proto_s, api_s)
                    bucket = grouped_repo.setdefault(
                        r_key,
                        {
                            "repo": repo_s,
                            "protocol": proto_s,
                            "api_base": api_s,
                            "perspectives": [],
                            "filter_revisions": [],
                            "subscription_ids": [],
                        },
                    )
                    persp_s = str(sub.get("perspective") or "")
                    if persp_s and persp_s not in bucket["perspectives"]:
                        bucket["perspectives"].append(persp_s)
                    frev = str(sub.get("filter_revision") or "")
                    if frev and frev not in bucket["filter_revisions"]:
                        bucket["filter_revisions"].append(frev)
                    sid = str(sub.get("subscription_id") or "")
                    if sid:
                        bucket["subscription_ids"].append(sid)
            active_repo = list(grouped_repo.values())

        return {
            "subscriptions": page,
            "active_pr_targets": active_pr,
            "active_repo_targets": active_repo,
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": has_more,
            "next_offset": next_offset if has_more else None,
        }

    def handle_get_list(self, *, deadline: float | None = None) -> tuple[int, dict[str, Any]]:
        try:
            return 200, self._envelope(
                self._list_result(
                    {"include_retired": False, "include_targets": True, "limit": DEFAULT_LIST_LIMIT, "offset": 0},
                    deadline=deadline,
                ),
            )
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

        if operation == "observe":
            try:
                validated = validate_observe_request(req)
            except ValueError:
                return 400, {"error": "invalid_subscription_request"}
            snap_doc = validated["snapshot"]
            snap = PRSnapshot(
                pr_state=snap_doc["pr_state"],
                merged=snap_doc["merged"],
                head_sha=snap_doc["head_sha"],
                mergeable=snap_doc["mergeable"],
                review_decision=snap_doc["review_decision"],
                checks_state=snap_doc["checks_state"],
                updated_at=snap_doc["updated_at"],
                provider=snap_doc["provider"],
            )
            try:
                with self._bounded_lock(deadline):
                    retired = self.store.observe_snapshot(
                        validated["repo"],
                        validated["number"],
                        snap,
                        protocol=validated["protocol"],
                        api_base=validated["api_base"],
                    )
            except ValueError:
                return 400, {"error": "invalid_subscription_request"}
            except TimeoutError:
                return 503, {"error": "subscription_store_timeout"}
            except (OSError, RuntimeError):
                return 503, {"error": "subscription_store_unavailable"}
            result = {"observed": True, "retired": retired, "retired_count": len(retired)}
            if retired:
                self._notify_async("retire", result)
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
