"""Exact, cursor-neutral native result observations over the existing carrier."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import json
from typing import TYPE_CHECKING, Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .client_read_budget import ReadDeadlineExpired, command_deadline, remaining
from .models import DelegatedResultSnapshot
from .remote_errors import RemoteBridgeError
from .result_snapshot import (
    DEFAULT_MAX_ITEMS,
    DEFAULT_MAX_TEXT_CHARS,
    MAX_MAX_ITEMS,
    MAX_MAX_TEXT_CHARS,
)

if TYPE_CHECKING:
    from .client import BridgeClient

OPERATION = "bridge.result_snapshot"
HTTP_CAPABILITY = "remote_native_result"
READ_TIMEOUT = 15.0


class ResultRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    session_id: str = Field(
        min_length=1, max_length=256, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:@-]*$"
    )
    native_session_id: str = Field(
        min_length=1, max_length=256, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:@-]*$"
    )
    represented: bool
    position: str | None = Field(default=None, max_length=2048)
    max_items: int = Field(default=DEFAULT_MAX_ITEMS, ge=1, le=MAX_MAX_ITEMS)
    max_text_chars: int = Field(default=DEFAULT_MAX_TEXT_CHARS, ge=256, le=MAX_MAX_TEXT_CHARS)


def parse_request(payload: dict[str, Any]) -> ResultRequest:
    try:
        return ResultRequest.model_validate(payload)
    except ValidationError as exc:
        raise RemoteBridgeError(
            400, "invalid_request", "invalid native result observation"
        ) from exc


def _content_text_chars(result: DelegatedResultSnapshot) -> int:
    def text(value: Any) -> int:
        if value is None:
            return 0
        if not isinstance(value, str):
            raise ValueError("invalid result text")
        return len(value)

    def mapping(value: Any) -> dict[str, Any]:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("invalid result content")
        return value

    def rows(value: Any) -> list[dict[str, Any]]:
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError("invalid result items")
        return [mapping(item) for item in value]

    latest = mapping(result.latest_result.value)
    active = mapping(result.state.active_work.value)
    tool = mapping(active.get("tool"))
    milestones = mapping(active.get("milestones"))
    # The producer's fixed fallback title is emitted after its text budget is spent.
    title = tool.get("title")
    total = 0 if title == "tool" else text(title)
    total += sum(text(tool.get(key)) for key in ("tool_call_id", "kind", "command"))
    total += sum(text(key) + text(value) for key, value in milestones.items())
    total += sum(text(latest.get(key)) for key in ("text", "stop_reason"))
    for item in rows(result.state.pending_input.value):
        total += sum(
            text(item.get(key))
            for key in ("tool_call_id", "message", "request_id", "request_family")
        )
        fields = item.get("fields") or []
        if not isinstance(fields, list):
            raise ValueError("invalid pending fields")
        total += sum(text(field) for field in fields)
    for item in rows(result.state.pending_messages.value):
        total += text(item.get("sender")) + text(item.get("kind"))
    total += sum(text(item.summary) + text(item.status) for item in result.incremental.items)
    return total


def validate_result(value: Any, request: ResultRequest) -> dict[str, Any]:
    try:
        result = DelegatedResultSnapshot.model_validate_json(
            json.dumps(value, allow_nan=False), strict=True
        )
        content_text_chars = _content_text_chars(result)
    except (ValueError, TypeError) as exc:
        raise RemoteBridgeError(
            502, "invalid_remote_result", "invalid native result snapshot"
        ) from exc
    identity = result.identity
    if (
        identity.requested_ref != request.session_id
        or identity.snapshot_session_id != request.session_id
        or identity.native_session_id != request.native_session_id
    ):
        raise RemoteBridgeError(
            409, "bridge_observation_identity_changed", "native result identity changed"
        )
    limits = result.limits
    pending_messages = result.state.pending_messages.value
    if (
        limits.max_items != request.max_items
        or limits.max_text_chars != request.max_text_chars
        or not 0 <= limits.used_text_chars <= request.max_text_chars
        or content_text_chars > request.max_text_chars
        or len(result.incremental.items) > request.max_items
        or (
            isinstance(pending_messages, list)
            and len(pending_messages) > request.max_items
        )
    ):
        raise RemoteBridgeError(502, "invalid_remote_result", "native result bounds changed")
    return result.model_dump(mode="json")


def read_native_result(
    client_factory: Callable[[], BridgeClient],
    request: ResultRequest,
) -> dict[str, Any]:
    """Keep health negotiation and the native read inside one HTTP deadline."""
    try:
        with command_deadline(READ_TIMEOUT):
            client = client_factory()
            remaining()
            method = (
                client.get_live_result_snapshot
                if request.represented
                else client.get_result_snapshot
            )
            result = method(
                request.session_id,
                require_native_identity=True,
                position=request.position,
                max_items=request.max_items,
                max_text_chars=request.max_text_chars,
            )
            remaining()
            return validate_result(result, request)
    except ReadDeadlineExpired as exc:
        raise RemoteBridgeError(
            504, "remote_operation_timeout", "native result observation timed out"
        ) from exc


async def read_observation(
    operation: str,
    payload: dict[str, Any],
    client_factory: Callable[[], BridgeClient],
) -> dict[str, Any]:
    if operation == "bridge.inventory":
        from .client import BridgeClientError

        focus = payload.get("activity_focus")
        if focus is not None and (not isinstance(focus, str) or not focus.strip() or len(focus) > 256):
            raise RemoteBridgeError(400, "invalid_bridge_selector", "invalid exact activity selector")
        options: dict[str, Any] = {"activity_focus": focus} if isinstance(focus, str) else {}
        include_retained = payload.get("include_retained_managed") is True
        try:
            client = client_factory()
            if include_retained:
                return await asyncio.to_thread(
                    client._list_bridges,
                    all_projects=True,
                    local_only=True,
                    identity_version=3,
                    include_retained_managed=True,
                    **options,
                )
            return await asyncio.to_thread(
                client.list_bridges, all_projects=True, local_only=True, **options,
            )
        except BridgeClientError as error:
            if error.status == 426:
                raise RemoteBridgeError(
                    426,
                    "unsupported_version",
                    "the hosting Bridge does not support the required inventory protocol or capability",
                    details={"bridge_inventory_answered": True},
                ) from error
            raise RemoteBridgeError(
                error.status, "remote_bridge_error", "the remote Bridge inventory read failed",
                details={"bridge_inventory_answered": True},
            ) from error
    observation = parse_request(
        {key: value for key, value in payload.items() if key not in {"operation", "version"}}
    )
    return await asyncio.to_thread(read_native_result, client_factory, observation)


class ResultTransport(Protocol):
    async def _request(
        self,
        host: str,
        payload: dict[str, Any],
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]: ...


class RemoteObservationMixin:
    async def bridge_inventory(
        self: ResultTransport, host: str, *, include_retained_managed: bool = False,
        activity_focus: str | None = None,
    ) -> dict[str, Any]:
        from .bridge_fleet_inventory import validate_report

        payload: dict[str, Any] = {"operation": "bridge.inventory"}
        if include_retained_managed:
            payload["include_retained_managed"] = True
        if activity_focus is not None:
            payload["activity_focus"] = activity_focus
        response = await self._request(host, payload, timeout=15.0)
        return validate_report(response.get("result"))

    async def result_snapshot(
        self: ResultTransport,
        host: str,
        *,
        session_id: str,
        native_session_id: str,
        represented: bool,
        position: str | None = None,
        max_items: int = DEFAULT_MAX_ITEMS,
        max_text_chars: int = DEFAULT_MAX_TEXT_CHARS,
    ) -> dict[str, Any]:
        request = parse_request(
            {
                "session_id": session_id,
                "native_session_id": native_session_id,
                "represented": represented,
                "position": position,
                "max_items": max_items,
                "max_text_chars": max_text_chars,
            }
        )
        try:
            response = await asyncio.wait_for(
                self._request(
                    host,
                    {"operation": OPERATION, **request.model_dump()},
                    timeout=READ_TIMEOUT,
                ),
                timeout=READ_TIMEOUT,
            )
        except (TimeoutError, asyncio.TimeoutError) as exc:
            raise RemoteBridgeError(
                504, "remote_operation_timeout", "native result observation timed out"
            ) from exc
        return validate_result(response.get("result"), request)
