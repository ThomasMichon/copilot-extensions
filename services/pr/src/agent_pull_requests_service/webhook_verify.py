"""Constant-time HMAC-SHA256 webhook verification and event classification for serve-master.

Supports both GitHub (`X-Hub-Signature-256: sha256=<hex>`, `X-GitHub-Event`) and
Gitea (`X-Gitea-Signature: <hex>` and/or `X-Hub-Signature-256`, `X-Gitea-Event`).
Webhook payloads are treated as authenticated refresh hints ("pings") and never as
authoritative PR facts; outbound action dispatches run only through explicitly
configured opt-in ``webhook-relay/v1`` rules using separate credentials.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Mapping
from typing import Literal

WEBHOOK_PROTOCOL = "agent-pull-requests.webhook-ping/v1"
MAX_WEBHOOK_BYTES = 262_144

REFRESH_EVENTS: frozenset[str] = frozenset(
    {
        "pull_request",
        "pull_request_approved",
        "pull_request_rejected",
        "pull_request_comment",
        "pull_request_review",
        "pull_request_review_comment",
        "pull_request_review_thread",
        "issue_comment",
        "check_run",
        "check_suite",
        "status",
        "push",
        "merge_group",
    }
)

_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_EVENT_RE = re.compile(r"^[a-z0-9_.-]{1,64}$")
_DELIVERY_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


def _header(headers: Mapping[str, str], name: str) -> str | None:
    target = name.casefold()
    for key, val in headers.items():
        if key.casefold() == target and isinstance(val, str):
            stripped = val.strip()
            return stripped if stripped else None
    return None


def verify_webhook_signature(
    raw_body: bytes,
    headers: Mapping[str, str],
    secret: str,
) -> bool:
    """Verify GitHub (`X-Hub-Signature-256`) and/or Gitea (`X-Gitea-Signature`) HMAC-SHA256.

    Fail closed: returns False if secret is empty, if neither signature header is
    present, or if any present signature header is malformed or does not match.
    If both headers are present, both must verify.
    """
    if not secret or not isinstance(raw_body, bytes):
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    hub_sig = _header(headers, "X-Hub-Signature-256")
    gitea_sig = _header(headers, "X-Gitea-Signature")
    if hub_sig is None and gitea_sig is None:
        return False
    if hub_sig is not None:
        prefix, sep, digest = hub_sig.partition("=")
        if prefix.casefold() != "sha256" or not sep or not _HEX64_RE.fullmatch(digest):
            return False
        if not hmac.compare_digest(digest.casefold(), expected):
            return False
    if gitea_sig is not None:
        if not _HEX64_RE.fullmatch(gitea_sig):
            return False
        if not hmac.compare_digest(gitea_sig.casefold(), expected):
            return False
    return True


def extract_webhook_event(headers: Mapping[str, str]) -> tuple[str, str | None]:
    """Extract normalized `(event_name, delivery_id)` from GitHub or Gitea headers."""
    raw_event = _header(headers, "X-GitHub-Event") or _header(headers, "X-Gitea-Event") or ""
    event = raw_event.casefold()
    if not _EVENT_RE.fullmatch(event):
        event = "unknown"
    raw_delivery = _header(headers, "X-GitHub-Delivery") or _header(headers, "X-Gitea-Delivery")
    delivery = raw_delivery if (raw_delivery and _DELIVERY_RE.fullmatch(raw_delivery)) else None
    return event, delivery


def classify_webhook_event(event: str) -> Literal["ping", "refresh", "ignore"]:
    """Classify a verified webhook event into `ping`, `refresh`, or `ignore`."""
    normalized = event.casefold()
    if normalized == "ping":
        return "ping"
    if normalized in REFRESH_EVENTS:
        return "refresh"
    return "ignore"
