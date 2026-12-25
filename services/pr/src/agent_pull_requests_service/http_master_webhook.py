"""Webhook-ping and optional declarative relay intake helper for ``HttpMasterServer``."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from .local_client import LocalWebhookUnsupported
from .webhook_verify import (
    WEBHOOK_PROTOCOL,
    classify_webhook_event,
    extract_webhook_event,
    verify_webhook_signature,
)

RETRYABLE_RELAY_REJECTIONS = frozenset({"queue_full", "closed"})


def load_webhook_relay_module() -> Any:
    """Import ``agent_pull_requests.webhook_relay`` on demand with a clear version error."""
    try:
        from agent_pull_requests import webhook_relay
    except ImportError as exc:
        raise RuntimeError(
            "webhook_relay_requires_newer_agent_pull_requests"
        ) from exc
    return webhook_relay


def process_verified_webhook(
    *,
    target: str,
    raw_body: bytes,
    headers: Mapping[str, str],
    secret: str,
    deadline: float,
    reader_factory: Callable[[str], Any],
    submit_relay: Callable[[str, str, str | None, bytes], list[dict[str, Any]]],
) -> tuple[int, dict[str, Any]]:
    """Verify HMAC, classify event, evaluate optional relays, and wake local observer."""
    if not verify_webhook_signature(raw_body, headers, secret):
        return 401, {"error": "invalid_webhook_signature"}
    event_name, delivery_id = extract_webhook_event(headers)
    kind = classify_webhook_event(event_name)
    if kind == "ping":
        return 200, {"protocol": WEBHOOK_PROTOCOL, "target": target, "pong": True}

    relays = submit_relay(target, event_name, delivery_id, raw_body)
    if any(item.get("status") in RETRYABLE_RELAY_REJECTIONS for item in relays):
        if kind == "refresh":
            # Keep read-only observer refresh decoupled from outbound relay saturation.
            try:
                reader = reader_factory(target)
                reader.deadline = deadline
                ping_fn = getattr(reader, "webhook_ping", None)
                if callable(ping_fn):
                    ping_fn(event=event_name, delivery_id=delivery_id)
            except (
                LocalWebhookUnsupported,
                OSError,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
            ):
                pass
        return 503, {
            "error": "webhook_relay_unavailable",
            "protocol": WEBHOOK_PROTOCOL,
            "target": target,
            "event": event_name,
            "relays": relays,
        }

    if kind == "ignore":
        if relays:
            return 202, {
                "protocol": WEBHOOK_PROTOCOL,
                "target": target,
                "accepted": True,
                "ignored": False,
                "event": event_name,
                "relays": relays,
            }
        return 202, {
            "protocol": WEBHOOK_PROTOCOL,
            "target": target,
            "accepted": False,
            "ignored": True,
            "event": event_name,
        }

    def _relay_or_error(err_status: int, err_code: str) -> tuple[int, dict[str, Any]]:
        if relays:
            return 202, {
                "protocol": WEBHOOK_PROTOCOL,
                "target": target,
                "accepted": True,
                "event": event_name,
                "relays": relays,
                "ping_error": err_code,
            }
        return err_status, {"error": err_code}

    try:
        reader = reader_factory(target)
        reader.deadline = deadline
        ping_fn = getattr(reader, "webhook_ping", None)
        if not callable(ping_fn):
            return _relay_or_error(503, "webhook_ping_unavailable")
        result = ping_fn(event=event_name, delivery_id=delivery_id)
        doc: dict[str, Any] = {
            "protocol": WEBHOOK_PROTOCOL,
            "target": target,
            "accepted": True,
            "event": event_name,
            "result": result,
        }
        if relays:
            doc["relays"] = relays
        return 202, doc
    except LocalWebhookUnsupported:
        return _relay_or_error(501, "webhook_ping_unsupported")
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return _relay_or_error(503, "pr_master_read_unavailable")
