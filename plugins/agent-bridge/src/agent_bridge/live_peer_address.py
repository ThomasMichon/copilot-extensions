"""Qualified addresses for represented peers, independent of conversation ids."""

from __future__ import annotations

import re
import asyncio
import time
import uuid
from dataclasses import dataclass
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from argparse import Namespace
    from .client import BridgeClient
    from .db import Database

_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]*")


def registration_is_routable(
    row: Mapping[str, object] | None,
    *,
    now: float | None = None,
) -> bool:
    """Return True only when a resolved live-session row represents a fresh active inbox."""
    if not isinstance(row, Mapping):
        return False
    status = row.get("status")
    if status is not None and status != "live":
        return False
    liveness = row.get("liveness")
    if liveness in {"stale", "wedged", "expired"}:
        return False
    updated_at = row.get("updated_at")
    if isinstance(updated_at, (int, float)) and not isinstance(updated_at, bool):
        from .db_core import LIVE_SESSION_STALE_SECONDS

        ref_now = time.time() if now is None else now
        if updated_at < ref_now - LIVE_SESSION_STALE_SECONDS:
            return False
    return True


def verify_local_reply_to(
    state: Any,
    reply_to: str | None,
    *,
    now: float,
    host: str | None = None,
    target: str | None = None,
    idempotency_key: str | None = None,
    reply_to_auto: bool = False,
) -> tuple[str | None, str | None]:
    """Verify a qualified ``reply_to`` targeting this local host has a fresh inbox."""
    effective, omitted_reason, _origin_token = bind_local_reply_to(
        state,
        reply_to,
        now=now,
        host=host,
        target=target,
        idempotency_key=idempotency_key,
        reply_to_auto=reply_to_auto,
    )
    return effective, omitted_reason


def bind_local_reply_to(
    state: Any,
    reply_to: str | None,
    *,
    now: float,
    host: str | None = None,
    target: str | None = None,
    idempotency_key: str | None = None,
    reply_to_auto: bool = False,
) -> tuple[str | None, str | None, str | None]:
    """Verify and bind a qualified ``reply_to`` targeting this local host.

    Foreign-machine qualified addresses and resolver-less fixtures pass through
    unchanged; a local-machine ``live:<host>:<project>:<worktree>`` address with
    no fresh live registration is omitted so recipients are not handed a
    guaranteed ``session_not_found`` trap. When ``idempotency_key`` is supplied,
    the omission decision is persisted per ``(host, target, idempotency_key)``
    so keyed retries keep the exact original wire payload even if local
    registration freshness changes between attempts. Returns ``origin_token``
    only to the caller that freshly created the binding so retries never clear
    an already-accepted or uncertain binding on a later 404.
    """
    from .remote_errors import RemoteBridgeError

    def _match_persisted(row: Mapping[str, Any]) -> tuple[str | None, str | None]:
        same_input = row["original_reply_to"] == reply_to and bool(row["reply_to_auto"]) == reply_to_auto
        both_auto = bool(row["reply_to_auto"]) and reply_to_auto
        if not (same_input or both_auto):
            raise RemoteBridgeError(
                409,
                "idempotency_conflict",
                "idempotency_key was already used with a different reply_to",
            )
        return row["effective_reply_to"], row["omitted_reason"]

    db = getattr(state, "db", None)
    keyed = (
        bool(idempotency_key)
        and host is not None
        and target is not None
        and db is not None
        and hasattr(db, "execute_read")
        and hasattr(db, "execute_write")
    )
    if keyed and db is not None:
        db.execute_write(
            "CREATE TABLE IF NOT EXISTS remote_reply_to_decisions ("
            "host TEXT NOT NULL, target TEXT NOT NULL, idempotency_key TEXT NOT NULL, "
            "original_reply_to TEXT, effective_reply_to TEXT, omitted_reason TEXT, "
            "reply_to_auto INTEGER NOT NULL DEFAULT 0, "
            "origin_token TEXT NOT NULL DEFAULT '', "
            "in_flight INTEGER NOT NULL DEFAULT 0, sticky INTEGER NOT NULL DEFAULT 0, "
            "updated_at REAL NOT NULL, "
            "PRIMARY KEY (host, target, idempotency_key))"
        )
        prior = db.execute_read(
            "SELECT original_reply_to, effective_reply_to, omitted_reason, "
            "reply_to_auto, origin_token, in_flight, sticky "
            "FROM remote_reply_to_decisions WHERE host=? AND target=? AND idempotency_key=?",
            (host, target, idempotency_key),
        )
        if prior and (prior[0]["in_flight"] > 0 or prior[0]["sticky"]):
            eff, reason = _match_persisted(prior[0])
            marked = db.execute_write(
                "UPDATE remote_reply_to_decisions SET in_flight = in_flight + 1 "
                "WHERE host=? AND target=? AND idempotency_key=? AND origin_token=? "
                "AND (in_flight > 0 OR sticky = 1)",
                (host, target, idempotency_key, prior[0]["origin_token"]),
            )
            if marked.rowcount == 1:
                return eff, reason, str(prior[0]["origin_token"])

    effective, omitted_reason = _evaluate_local_reply_to(state, reply_to, now=now)

    if keyed and db is not None:
        origin_token = uuid.uuid4().hex
        for _ in range(2):
            db.execute_write(
                "INSERT INTO remote_reply_to_decisions "
                "(host, target, idempotency_key, original_reply_to, effective_reply_to, "
                "omitted_reason, reply_to_auto, origin_token, in_flight, sticky, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 0, ?) "
                "ON CONFLICT(host, target, idempotency_key) DO UPDATE SET "
                "original_reply_to = CASE "
                "WHEN remote_reply_to_decisions.in_flight = 0 AND remote_reply_to_decisions.sticky = 0 "
                "THEN excluded.original_reply_to "
                "ELSE remote_reply_to_decisions.original_reply_to END, "
                "effective_reply_to = CASE "
                "WHEN remote_reply_to_decisions.in_flight = 0 AND remote_reply_to_decisions.sticky = 0 "
                "THEN excluded.effective_reply_to "
                "ELSE remote_reply_to_decisions.effective_reply_to END, "
                "omitted_reason = CASE "
                "WHEN remote_reply_to_decisions.in_flight = 0 AND remote_reply_to_decisions.sticky = 0 "
                "THEN excluded.omitted_reason "
                "ELSE remote_reply_to_decisions.omitted_reason END, "
                "reply_to_auto = CASE "
                "WHEN remote_reply_to_decisions.in_flight = 0 AND remote_reply_to_decisions.sticky = 0 "
                "THEN excluded.reply_to_auto "
                "ELSE remote_reply_to_decisions.reply_to_auto END, "
                "origin_token = CASE "
                "WHEN remote_reply_to_decisions.in_flight = 0 AND remote_reply_to_decisions.sticky = 0 "
                "THEN excluded.origin_token "
                "ELSE remote_reply_to_decisions.origin_token END, "
                "in_flight = CASE "
                "WHEN remote_reply_to_decisions.in_flight = 0 AND remote_reply_to_decisions.sticky = 0 "
                "THEN 1 "
                "WHEN (remote_reply_to_decisions.original_reply_to IS excluded.original_reply_to "
                "AND remote_reply_to_decisions.reply_to_auto = excluded.reply_to_auto) "
                "OR (remote_reply_to_decisions.reply_to_auto = 1 "
                "AND excluded.reply_to_auto = 1) "
                "THEN remote_reply_to_decisions.in_flight + 1 "
                "ELSE remote_reply_to_decisions.in_flight END, "
                "sticky = CASE "
                "WHEN remote_reply_to_decisions.in_flight = 0 AND remote_reply_to_decisions.sticky = 0 "
                "THEN 0 "
                "ELSE remote_reply_to_decisions.sticky END, "
                "updated_at = CASE "
                "WHEN remote_reply_to_decisions.in_flight = 0 AND remote_reply_to_decisions.sticky = 0 "
                "THEN excluded.updated_at "
                "ELSE remote_reply_to_decisions.updated_at END",
                (
                    host, target, idempotency_key, reply_to, effective, omitted_reason,
                    1 if reply_to_auto else 0, origin_token, now,
                ),
            )
            winner = db.execute_read(
                "SELECT original_reply_to, effective_reply_to, omitted_reason, "
                "reply_to_auto, origin_token, in_flight, sticky "
                "FROM remote_reply_to_decisions WHERE host=? AND target=? AND idempotency_key=?",
                (host, target, idempotency_key),
            )
            if winner and (winner[0]["in_flight"] > 0 or winner[0]["sticky"]):
                eff, reason = _match_persisted(winner[0])
                return eff, reason, str(winner[0]["origin_token"])
    return effective, omitted_reason, None


def settle_reply_to_decision(
    state: Any,
    *,
    host: str,
    target: str,
    idempotency_key: str | None,
    origin_token: str | None,
    admitted_or_uncertain: bool,
) -> None:
    """Settle one attempt against a persisted keyed reply-to binding.

    Accepted or uncertain outcomes mark the binding ``sticky=1`` so later
    transient 404 retries preserve the original wire payload. Proven
    non-admission (400/404/422) decrements ``in_flight`` and deletes the
    binding once every participating attempt has been confirmed refused.
    """
    if not idempotency_key or not origin_token:
        return
    db = getattr(state, "db", None)
    if db is None or not hasattr(db, "execute_write"):
        return
    if not db.execute_read(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='remote_reply_to_decisions'",
    ):
        return
    if admitted_or_uncertain:
        db.execute_write(
            "UPDATE remote_reply_to_decisions "
            "SET sticky = 1, "
            "in_flight = CASE WHEN in_flight > 0 THEN in_flight - 1 ELSE 0 END "
            "WHERE host=? AND target=? AND idempotency_key=? AND origin_token=?",
            (host, target, idempotency_key, origin_token),
        )
        return
    db.execute_write(
        "UPDATE remote_reply_to_decisions "
        "SET in_flight = CASE WHEN in_flight > 0 THEN in_flight - 1 ELSE 0 END "
        "WHERE host=? AND target=? AND idempotency_key=? AND origin_token=?",
        (host, target, idempotency_key, origin_token),
    )
    db.execute_write(
        "DELETE FROM remote_reply_to_decisions "
        "WHERE host=? AND target=? AND idempotency_key=? AND origin_token=? "
        "AND in_flight = 0 AND sticky = 0",
        (host, target, idempotency_key, origin_token),
    )


def _evaluate_local_reply_to(
    state: Any,
    reply_to: str | None,
    *,
    now: float,
) -> tuple[str | None, str | None]:
    if not reply_to:
        return reply_to, None
    try:
        address = LivePeerAddress.parse(reply_to)
    except ValueError:
        return reply_to, None
    if address is None:
        return reply_to, None
    from .bridge_inventory import BridgeSelectionError
    from .bridge_observations import local_machine
    from .represented_scope import resolve_registration

    local_host = local_machine(getattr(state, "resolver", None))
    if not local_host or address.machine.casefold() != local_host.casefold():
        return reply_to, None
    if getattr(state, "db", None) is None:
        return reply_to, None
    try:
        row = resolve_registration(state, reply_to, now=now, qualified_peer=True)
    except BridgeSelectionError as exc:
        if exc.status == 503:
            return None, "local_reply_to_unverified"
        return None, "local_reply_to_unregistered"
    except ValueError:
        return None, "local_reply_to_unregistered"
    if not registration_is_routable(row, now=now):
        return None, "local_reply_to_unregistered"
    return reply_to, None


@dataclass(frozen=True)
class LivePeerAddress:
    machine: str
    project: str
    worktree: str

    def __str__(self) -> str:
        return f"live:{self.machine}:{self.project}:{self.worktree}"

    @classmethod
    def parse(cls, handle: str) -> LivePeerAddress | None:
        if not handle.startswith("live:"):
            return None
        parts = handle.split(":")
        if (len(parts) != 4 or len(handle) > 256
                or _PART.fullmatch(parts[1]) is None
                or any(_PART.fullmatch(segment) is None for segment in parts[2].split("/"))
                or _PART.fullmatch(parts[3]) is None):
            raise ValueError("peer address must be live:<machine>:<project>:<worktree>")
        return cls(*parts[1:])

    @classmethod
    def from_registration(cls, row: Mapping[str, object]) -> LivePeerAddress | None:
        if not registration_is_routable(row):
            return None
        parts = [row.get(key) for key in ("machine", "repo", "worktree_id")]
        if any(not isinstance(part, str) or not part for part in parts):
            return None
        try:
            return cls.parse("live:" + ":".join(str(part) for part in parts))
        except ValueError:
            return None


def validate_live_handle(value: Any, *, field: str, qualified_peer: bool = False) -> str:
    from .remote_errors import RemoteBridgeError
    from .remote_operations import validate_session_id

    if not qualified_peer:
        try:
            return validate_session_id(value, field=field)
        except RemoteBridgeError:
            if not isinstance(value, str) or not value.startswith("live:"):
                raise
    if isinstance(value, str) and value.startswith("live:"):
        try:
            LivePeerAddress.parse(value)
        except ValueError as exc:
            raise RemoteBridgeError(400, "invalid_request", f"{field}: {exc}") from exc
        return value
    raise RemoteBridgeError(400, "invalid_request", f"{field}: expected a live peer address")


def peer_operation_timeout(timeout: float, *, wait: bool, wait_timeout: float) -> float:
    return max(timeout, wait_timeout + 15.0) if wait else timeout


def peer_target_after_lookup(target: str, prompt: str, *, live: bool) -> LivePeerAddress | None:
    from .send_outcome import SendRefused

    try:
        address = None if live else LivePeerAddress.parse(target)
    except ValueError as exc:
        raise SendRefused(
            "refused_unavailable", reason="invalid_address", retryable=False,
            target=target, error=str(exc),
        ) from exc
    if address is not None and not prompt.strip():
        raise SendRefused(
            "refused_unavailable", reason="empty_message", retryable=False,
            target=target, error="Refusing to deliver an empty peer message.",
        )
    return address


def caller_reply_address(args: Namespace, client_factory: Callable[[], BridgeClient],
                         worktree_handle: Callable[[], str | None]) -> str | None:
    import os
    import sys
    from .protocol import QUALIFIED_LIVE_PEER_PROTOCOL_VERSION

    explicit = getattr(args, "reply_to", None)
    if isinstance(explicit, str) and explicit:
        return explicit
    handle = worktree_handle()
    session = (os.environ.get("AGENT_BRIDGE_SESSION_ID") or os.environ.get("SESSION_ID")
               or os.environ.get("COPILOT_AGENT_SESSION_ID"))
    candidate = os.environ.get("COPILOT_AGENT_SESSION_ID") or session or handle
    if candidate:
        client = client_factory()
        if client.daemon_supports(QUALIFIED_LIVE_PEER_PROTOCOL_VERSION):
            address = LivePeerAddress.from_registration(client.resolve_live_session(candidate))
            if address is not None:
                return str(address)
    if candidate or handle:
        print("[!] Caller daemon or registration lacks qualified reply support; reply-to is local-only.",
              file=sys.stderr)
    return handle or session


def send_remote_peer(client: BridgeClient, args: Namespace, address: LivePeerAddress, *, sender: str,
                     reply_to: str | None, kind: str, delivery: str, prompt: str) -> dict[str, Any]:
    """Explicit peer targets never fall through to agent creation."""
    import sys

    from .send_outcome import SendRefused

    auto_reply = not getattr(args, "reply_to", None)
    if reply_to and auto_reply:
        try:
            qualified = LivePeerAddress.parse(reply_to)
        except ValueError:
            qualified = None
        if qualified is None:
            print("[!] Omitting a local-only automatic reply address from the remote message.",
                  file=sys.stderr)
            reply_to = None
    wait = getattr(args, "wait_reply", False) and not getattr(args, "no_wait", False)
    wait_timeout = getattr(args, "reply_timeout", 120.0) if wait else 120.0
    result = client.send_remote_live_message(
        address.machine, str(address), sender=sender, message=prompt,
        reply_to=reply_to, kind=kind, delivery=delivery, wait=wait,
        wait_timeout=wait_timeout,
        expected_session_id=getattr(args, "expected_session_id", None),
        idempotency_key=getattr(args, "idempotency_key", None),
        timeout=peer_operation_timeout(20.0, wait=wait, wait_timeout=wait_timeout),
        qualified_peer=True,
        **({"reply_to_auto": True} if auto_reply else {}),
    )
    if not result.get("message_id"):
        raise SendRefused(
            "refused_unavailable", reason="invalid_receipt", retryable=False,
            target=str(address), error="Remote peer delivery returned no message receipt.",
        )
    return result


def resolve_qualified_peer(db: Database, address: LivePeerAddress, *, now: float,
                           stale_seconds: float) -> dict[str, Any] | None:
    rows = db.execute_read(
        "SELECT * FROM live_sessions WHERE machine=? COLLATE NOCASE "
        "AND repo=? COLLATE NOCASE AND worktree_id=? AND status='live' "
        "AND updated_at>=? ORDER BY registered_at DESC, updated_at DESC LIMIT 1",
        (address.machine, address.project, address.worktree, now - stale_seconds),
    )
    return dict(rows[0]) if rows else None


def current_worktree_session(db: Database, worktree: str, *, now: float, stale_seconds: float,
                             machine: str | None = None, project: str | None = None,
                             include_wedged: bool = False) -> str | None:
    """Order incarnations by registration, never by a later old-head heartbeat.

    Fresh live rows serve messaging; wedged rows are readable only when explicitly
    requested for result inspection. Expired takeover rows never regain current.
    Missing identity scope retains the legacy unqualified worktree lookup.
    """
    status = "(status='live' AND updated_at>=?)"
    if include_wedged:
        status = f"(status='wedged' OR {status})"
    rows = db.execute_read(
        f"SELECT session_id FROM live_sessions WHERE worktree_id=? AND {status} "
        "AND (? IS NULL OR machine=? COLLATE NOCASE) "
        "AND (? IS NULL OR repo=? COLLATE NOCASE) "
        "ORDER BY registered_at DESC, updated_at DESC LIMIT 1",
        (worktree, now - stale_seconds, machine, machine, project, project),
    )
    return rows[0]["session_id"] if rows else None


def peer_reply_requested(payload: dict[str, Any]) -> bool:
    return (
        payload.get("qualified_peer") is True
        or payload.get("reply_to") is not None or payload.get("wait") is True
    )


def peer_wait_timeout(value: Any) -> float:
    from .live_message_models import validate_live_reply_timeout
    from .remote_errors import RemoteBridgeError
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RemoteBridgeError(400, "invalid_request", "wait_timeout must be a finite number between 0 and 600 seconds")
    try:
        return validate_live_reply_timeout(value)
    except ValueError as exc:
        raise RemoteBridgeError(400, "invalid_request", f"wait_timeout {exc}") from exc


async def require_peer_reply_protocol(client: BridgeClient) -> None:
    from .protocol import QUALIFIED_LIVE_PEER_PROTOCOL_VERSION
    from .remote_errors import RemoteBridgeError
    if not await asyncio.to_thread(client.daemon_supports, QUALIFIED_LIVE_PEER_PROTOCOL_VERSION):
        raise RemoteBridgeError(
            426, "unsupported_version", f"the hosting Bridge requires HTTP protocol {QUALIFIED_LIVE_PEER_PROTOCOL_VERSION} for peer replies",
        )


async def deliver_remote_peer(client: BridgeClient, payload: dict[str, Any]) -> dict[str, Any]:
    from .remote_operations import (
        MAX_IDEMPOTENCY_KEY_LENGTH, MAX_SESSION_ID_LENGTH, LIVE_MESSAGE_DELIVERIES,
        validate_caller_id, validate_message, validate_optional_bool,
        validate_optional_id, validate_session_id,
    )
    from .remote_errors import RemoteBridgeError

    if peer_reply_requested(payload):
        await require_peer_reply_protocol(client)
    qualified_peer = validate_optional_bool(payload, "qualified_peer")
    target = validate_live_handle(payload.get("target"), field="target", qualified_peer=qualified_peer)
    sender = validate_caller_id(payload.get("sender"), field="sender")
    message = validate_message(payload.get("message"), field="message")
    idempotency_key = validate_optional_id(
        payload.get("idempotency_key"), field="idempotency_key", maximum=MAX_IDEMPOTENCY_KEY_LENGTH,
    )
    expected_session_id = validate_optional_id(
        payload.get("expected_session_id"), field="expected_session_id", maximum=MAX_SESSION_ID_LENGTH,
    )
    reply_to = payload.get("reply_to")
    if reply_to is not None:
        reply_to = validate_live_handle(reply_to, field="reply_to")
    wait = validate_optional_bool(payload, "wait")
    reply_options: dict[str, Any] = {}
    if reply_to is not None:
        reply_options["reply_to"] = reply_to
    if wait:
        reply_options["wait_timeout"] = peer_wait_timeout(payload.get("wait_timeout", 120.0))
    live = await asyncio.to_thread(
        client.resolve_live_session, target, **({"qualified_peer": True} if qualified_peer else {}),
    )
    if not live:
        raise RemoteBridgeError(404, "session_not_found", f"live session target {target} was not found")
    session_id = validate_session_id(live.get("session_id"))
    kind = payload.get("kind") or "prompt"
    if kind not in {"notify", "prompt", "status-check"}:
        raise RemoteBridgeError(400, "invalid_request", "kind is not supported")
    delivery = payload.get("delivery") or "queue"
    if delivery not in LIVE_MESSAGE_DELIVERIES:
        raise RemoteBridgeError(400, "invalid_request", "delivery is not supported")
    return await asyncio.to_thread(
        client.send_live_message, session_id, sender=sender, body=message, kind=kind,
        delivery=delivery, wait=wait, idempotency_key=idempotency_key,
        expected_session_id=expected_session_id, **reply_options,
    )
