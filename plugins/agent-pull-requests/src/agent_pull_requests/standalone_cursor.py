"""Encode and decode the standalone CLI's acknowledged wait baselines."""

from __future__ import annotations

import base64
import json
from typing import Any

from .watch_contract import PRSnapshot


def cursor_fields(snap: PRSnapshot) -> dict[str, Any]:
    """Return the snapshot fields that define cursor equality."""
    fields: dict[str, Any] = {
        "pr_state": snap.pr_state,
        "merged": snap.merged,
        "head_sha": snap.head_sha,
        "mergeable": snap.mergeable,
        "review_decision": snap.review_decision,
        "checks_state": snap.checks_state,
        "updated_at": snap.updated_at,
    }
    if isinstance(snap.observation, dict):
        fields["observation"] = snap.observation
    return fields


def snapshot_cursor(snap: PRSnapshot) -> str:
    """Encode an acknowledged baseline ``PRSnapshot`` into an opaque cursor token."""
    canonical = json.dumps(
        cursor_fields(snap),
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    encoded = base64.urlsafe_b64encode(canonical).decode("ascii").rstrip("=")
    return "cur1." + encoded


def decode_cursor(token: str, *, provider: str = "") -> PRSnapshot | None:
    """Decode a ``cur1.<base64url>`` baseline cursor back into its ``PRSnapshot``."""
    stripped = token.strip()
    if not stripped.startswith("cur1."):
        return None
    body = stripped[5:]
    padding = "=" * ((4 - len(body) % 4) % 4)
    try:
        raw = base64.urlsafe_b64decode(body + padding)
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    obs = parsed.get("observation")
    return PRSnapshot(
        pr_state=str(parsed.get("pr_state") or "open"),
        merged=bool(parsed.get("merged", False)),
        head_sha=str(parsed.get("head_sha") or ""),
        mergeable=str(parsed.get("mergeable") or ""),
        review_decision=str(parsed.get("review_decision") or ""),
        checks_state=str(parsed.get("checks_state") or "").lower(),
        updated_at=str(parsed.get("updated_at") or ""),
        provider=provider,
        observation=obs if isinstance(obs, dict) else None,
    )
