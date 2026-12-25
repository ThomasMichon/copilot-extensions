"""Canonical bounded handler operations for an admitted local repository profile."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
import json
import re
import time
from typing import TYPE_CHECKING, Protocol, TypeVar, cast

from fleet_manager.gateway_service_channel import BODY_BYTES
from fleet_manager.gateway_service_handler import BoundedServiceResponse, RequestDisconnected
from fleet_manager.gateway_service_handler import ServiceResponse
from fleet_manager.local_service_handler import LocalServiceRequest
from single_instance_lease import OperationLockedError

from .repository_subscriptions import (
    OPERATIONS, RepositoryHistoryGap, RepositoryRequestConflict, RepositoryRequestExpired,
    RepositorySubscriptions,
    contract,
)
from .watch_replay_store import ReplayCallerExpired, json_object
from .watch_replay_store import ReplayStore
from .watch_replay import ConsumerScope
from .repository_contract import CONSUMER_BINDING_PROTOCOL, RepositoryIdentity
from .repository_projection import RepositoryProjection
from .filtered_projection import FilteredProjection
from .filtered_state import Checkpoint, Document
from .refresh_hints import (
    MAX_PENDING_REFRESH_HINTS,
    REFRESH_HINT_PROTOCOL,
    RefreshHintQueueFull,
    validate_refresh_hint_number,
)
from .repository_stream import LocalStreamResponse

if TYPE_CHECKING:
    from .repository_passive import PassiveRepositoryView

PATH = re.compile(r"/v1/(repositories|populations)/([a-z0-9][a-z0-9-]{0,63})/([a-z]+(?:-[a-z]+)*)")
_Projection = RepositoryProjection | FilteredProjection
_Response = ServiceResponse | BoundedServiceResponse | LocalStreamResponse
_T = TypeVar("_T")


class _Subscriptions(Protocol):
    def execute(
        self, key: str, consumer: str, operation: str, payload: Document, *,
        expires_at: int, checkpoint: Checkpoint | None = None,
    ) -> Document: ...


class _SubscriptionFactory(Protocol):
    def __call__(self, projection: _Projection) -> _Subscriptions: ...


class RepositoryGatewayOwner(Protocol):
    store: ReplayStore
    repositories: _Projection | None
    bindings: Mapping[tuple[str, str], ConsumerScope]
    passive_view: PassiveRepositoryView | None
    _closing: bool
    _tasks: set[asyncio.Task[_Response]]

    def _check(self, request: LocalServiceRequest) -> None: ...
    def _completed(self, task: asyncio.Task[_Response]) -> None: ...


def profile(owner: RepositoryGatewayOwner) -> tuple[
    str, dict[str, tuple[set[str], set[str]]], _SubscriptionFactory, Callable[[], dict[str, object]],
]:
    if owner.store.repository_filtered:
        from . import filtered_subscriptions
        return "populations", filtered_subscriptions.OPERATIONS, (
            cast(_SubscriptionFactory, filtered_subscriptions.FilteredSubscriptions)
        ), (lambda: filtered_subscriptions.contract(native_groups=owner.store.repository_filtered_groups))
    return "repositories", OPERATIONS, cast(_SubscriptionFactory, RepositorySubscriptions), (
        lambda: contract(reviewer_actions=owner.store.repository_activity)
    )


def response(status: int, value: Document) -> BoundedServiceResponse:
    return BoundedServiceResponse(
        status, (("content-type", "application/json"), ("cache-control", "no-store")),
        json.dumps(value, allow_nan=False).encode(),
    )


def admitted_operation(
    owner: RepositoryGatewayOwner, request: LocalServiceRequest, operation: Callable[[], _T],
) -> _T:
    """Wait for shared transaction custody only within the original caller budget."""
    while True:
        owner.store.check_current(request.context.expires_at, lambda: owner._check(request))
        try:
            return operation()
        except OperationLockedError:
            time.sleep(.01)


async def handle(owner: RepositoryGatewayOwner, request: LocalServiceRequest) -> _Response:
    """Use only the transport-derived principal and existing admitted scope map."""
    route, operations, subscriptions, declaration = profile(owner)
    if request.target == f"/v1/{route}":
        return await listing(owner, request)
    matched = PATH.fullmatch(request.target)
    if matched is None or matched[1] != route:
        return response(404, {"error": "repository_route_not_found"})
    _, target, operation = matched.groups()
    scope = owner.bindings.get((request.context.principal, target))
    if scope is None or owner.repositories is None or not owner.store.repository_continuing:
        return response(403, {"error": "repository_scope_refused"})
    identity = owner.repositories.identities.get(scope.account)
    if identity is None or identity.repo != scope.repo:
        return response(403, {"error": "repository_binding_refused"})
    if owner._closing:
        return response(503, {"error": "repository_service_draining"})
    binding = {"protocol": declaration()["protocol"], "namespace": owner.store.namespace,
               "repository_key": identity.key, "target": target}
    passive_view = getattr(owner, "passive_view", None)
    if operation == "capabilities":
        if request.method != "GET" or request.body:
            return response(400, {"error": "invalid_repository_capabilities"})
        extra: Document = {"driver": cast(FilteredProjection, owner.repositories).capabilities[identity.key]} if (
            owner.store.repository_filtered
        ) else {}
        if owner.store.repository_activity and not owner.store.repository_filtered:
            from .repository_stream import capability
            extra["stream"] = capability()
        if route == "repositories":
            if passive_view is not None:
                from .repository_passive import PROTOCOL as DISPLAY_PROTOCOL
                extra["display_query"] = DISPLAY_PROTOCOL
            extra["consumer_binding"] = {
                "protocol": CONSUMER_BINDING_PROTOCOL, "consumer": scope.consumer,
            }
            if callable(getattr(owner, "on_wake", None)):
                extra["webhook_ping"] = {
                    "protocol": "agent-pull-requests.webhook-ping/v1", "supported": True,
                }
            if callable(getattr(owner, "on_refresh_hint", None)):
                extra["refresh_hint"] = {
                    "protocol": REFRESH_HINT_PROTOCOL,
                    "supported": True,
                    "max_pending": MAX_PENDING_REFRESH_HINTS,
                }
        return response(200, {**binding, **declaration(), "identity": identity.document(), **extra})
    streaming = operation == "stream" and owner.store.repository_activity and not owner.store.repository_filtered
    webhook_ping = operation == "webhook-ping" and route == "repositories"
    refresh_hint = operation == "refresh-hint" and route == "repositories"
    display = operation == "display-query" and route == "repositories"
    if display:
        if passive_view is None:
            return response(404, {"error": "display_query_unsupported"})
        from .repository_passive import PROTOCOL as DISPLAY_PROTOCOL
        binding["protocol"] = DISPLAY_PROTOCOL
    if (
        operation not in operations and not (streaming or webhook_ping or refresh_hint or display)
        or request.method != "POST"
    ):
        return response(405, {"error": "repository_operation_refused"})
    if len(request.body) > BODY_BYTES:
        return response(413, {"error": "repository_request_limit"})
    if dict(request.headers).get("content-type", "").split(";")[0] != "application/json":
        return response(415, {"error": "repository_json_required"})
    try:
        value = json_object(request.body)
        required = {"protocol", "namespace", "repository_key", "request"}
        optional = {"expected_consumer"} if route == "repositories" else {"storage"}
        if not required <= value.keys() or value.keys() - required - optional or (
            not isinstance(value["request"], dict)
        ):
            raise ValueError
        if any(value[name] != binding[name] for name in ("protocol", "namespace", "repository_key")):
            return response(409, {"error": "repository_binding_mismatch"})
        if route == "populations":
            if owner.store.repository_filtered_groups:
                if value.get("storage") != "repository_cache_version:4":
                    return response(409, {"error": "repository_binding_mismatch"})
            elif "storage" in value:
                return response(409, {"error": "repository_binding_mismatch"})
        if "expected_consumer" in value and value["expected_consumer"] != scope.consumer:
            return response(409, {"error": "repository_consumer_mismatch"})
    except (ValueError, UnicodeError, RecursionError):
        return response(400, {"error": "invalid_repository_request"})
    if len(owner._tasks) >= 8:
        return response(503, {"error": "repository_service_busy"})

    if webhook_ping:
        req_body = value["request"]
        if req_body.keys() - {"event", "delivery_id"}:
            return response(400, {"error": "invalid_repository_request"})
        for field, limit in (("event", 64), ("delivery_id", 128)):
            if field in req_body:
                raw_field = req_body[field]
                if (
                    not isinstance(raw_field, str)
                    or not 1 <= len(raw_field) <= limit
                    or not raw_field.isprintable()
                ):
                    return response(400, {"error": "invalid_repository_request"})
        wake_fn = getattr(owner, "on_wake", None)
        if not callable(wake_fn):
            return response(503, {"error": "webhook_ping_unavailable"})
        try:
            owner._check(request)
            result = wake_fn(target)
        except RequestDisconnected:
            return response(503, {"error": "repository_request_unavailable", "outcome": "uncertain"})
        return response(202, {**binding, "result": result})

    if refresh_hint:
        req_body = value["request"]
        if set(req_body) != {"number"}:
            return response(400, {"error": "invalid_repository_request"})
        try:
            pr_number = validate_refresh_hint_number(req_body["number"])
        except ValueError:
            return response(400, {"error": "invalid_repository_request"})
        hint_fn = getattr(owner, "on_refresh_hint", None)
        if not callable(hint_fn):
            return response(503, {"error": "refresh_hint_unavailable"})
        try:
            owner._check(request)
            result = hint_fn(target, identity.key, pr_number)
        except RefreshHintQueueFull:
            return response(429, {"error": "refresh_hint_queue_full"})
        except RequestDisconnected:
            return response(503, {"error": "repository_request_unavailable", "outcome": "uncertain"})
        except ValueError:
            return response(400, {"error": "invalid_repository_request"})
        return response(202, {**binding, "result": result})

    stream = None
    if streaming:
        from .repository_stream import RepositoryStream
        try:
            stream = RepositoryStream(
                subscriptions(owner.repositories), identity.key, scope.consumer,
                value["request"], dict(request.headers).get("last-event-id"),
            )
        except RepositoryRequestConflict:
            return response(409, {"error": "repository_stream_binding_mismatch"})
        except ValueError:
            return response(400, {"error": "invalid_repository_stream"})

    def execute_request() -> Document:
        def checkpoint() -> None:
            owner._check(request)
            if request.context.namespace != owner.store.namespace:
                raise RequestDisconnected()
        checkpoint()
        if stream is not None:
            return admitted_operation(owner, request, lambda: stream.sample(
                expires_at=request.context.expires_at, checkpoint=checkpoint,
            ))
        if display and passive_view is not None:
            return admitted_operation(owner, request, lambda: passive_view.query(
                identity.key, value["request"], expires_at=request.context.expires_at, checkpoint=checkpoint,
            ))
        return admitted_operation(owner, request, lambda: (
            subscriptions(cast(_Projection, owner.repositories)).execute(
                identity.key, scope.consumer, operation, value["request"],
                expires_at=request.context.expires_at, checkpoint=checkpoint,
            )
        ))

    def execute() -> Document:
        if operation != "next-actions" and stream is None:
            return execute_request()
        from .repository_read_trace import read
        return read(
            execute_request, target=target, repository_key=identity.key,
            payload=value["request"], stream=stream is not None,
        )

    async def dispatch() -> _Response:
        try:
            result = await asyncio.to_thread(execute)
            owner._check(request)
            if stream is not None:
                from .repository_stream import chunks
                return LocalStreamResponse(chunks(stream, result, execute, lambda: owner._check(request)))
            selected = response(200, {**binding, "result": result})
            if len(selected.body) > request.response_limit:
                return response(413, {"error": "repository_response_limit", "outcome": "uncertain"})
            return selected
        except RepositoryHistoryGap:
            return response(410, {"error": "repository_history_gap", "resync": "query_then_subscribe"})
        except RepositoryRequestExpired:
            return response(410, {
                "error": "repository_request_expired", "reconcile": "inspect-request",
            })
        except RepositoryRequestConflict:
            return response(409, {"error": "repository_request_conflict"})
        except KeyError:
            return response(404, {"error": "repository_registration_not_found"})
        except (RequestDisconnected, ReplayCallerExpired, OperationLockedError):
            return response(503, {"error": "repository_request_unavailable", "outcome": "uncertain"})
        except (ValueError, UnicodeError, RecursionError):
            return response(400, {"error": "invalid_repository_request"})

    task = asyncio.create_task(dispatch())
    owner._tasks.add(task)
    task.add_done_callback(owner._completed)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        request.lifetime.close()
        raise


async def listing(owner: RepositoryGatewayOwner, request: LocalServiceRequest) -> _Response:
    """List only admitted configured repositories from one cache transaction."""
    if request.method != "GET" or request.body:
        return response(400, {"error": "invalid_repository_listing"})
    if owner._closing or len(owner._tasks) >= 8 or owner.repositories is None:
        return response(503, {"error": "repository_service_unavailable"})
    selected = {
        target: scope.account for (principal, target), scope in owner.bindings.items()
        if principal == request.context.principal and scope.account in owner.repositories.identities
    }
    def execute() -> list[Document]:
        def read(document: Document) -> list[Document]:
            cached = {
                RepositoryIdentity.parse(row["identity"]).key: row
                for row in document["repository_cache"]["repositories"]
            }
            return [{
                "target": target, "identity": cast(_Projection, owner.repositories).identities[key].document(),
                "inventory": cached[key]["inventory"] if key in cached else {"outcome": "unknown"},
                "known_members": (
                    len(cached[key]["pulls"]) if owner.store.repository_filtered
                    else sum(pull["member"] for pull in cached[key]["pulls"])
                ) if key in cached else 0,
            } for target, key in selected.items()]
        return admitted_operation(owner, request, lambda: (
            owner.store._review_transaction(
                read, persist=False, expires_at=request.context.expires_at,
                checkpoint=lambda: owner._check(request),
            )
        ))
    async def dispatch() -> _Response:
        try:
            result = await asyncio.to_thread(execute)
            owner._check(request)
            return response(200, {
                **profile(owner)[3](), "namespace": owner.store.namespace, "repositories": result,
            })
        except (RequestDisconnected, ReplayCallerExpired, OperationLockedError):
            return response(503, {"error": "repository_request_unavailable"})
    task = asyncio.create_task(dispatch())
    owner._tasks.add(task)
    task.add_done_callback(owner._completed)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        request.lifetime.close()
        raise
