"""Coalesced notice admission through the existing inbox transaction."""

from __future__ import annotations

import hashlib
import time
from typing import Any

from .db_core import LIVE_SESSION_STALE_SECONDS
from .live_exact_end_state import (
    live_end_fence_active,
    live_end_worktree_fence_active,
    live_inbox_custody_guard,
    live_registration_guard,
)
from .live_message_enqueue import LiveMessageEnqueue, _duplicate, _enrolled_admission, _insert
from .runtime_custody import RuntimeCustodyError


def deliver_notice(
    db: Any, subscription_id: str, *, admission: Any = None, refusal: str | None = None,
) -> int | None:
    # Coordinate notice admission with exact-retirement fences and the same
    # custody -> registration guard order used by inbox producers.
    sub_lookup = db.execute_read(
        "SELECT watcher, unread, acked, notice_id FROM bridge_status_subscriptions WHERE id=?",
        (subscription_id,),
    )
    if not sub_lookup:
        return None
    sub0 = sub_lookup[0]
    if sub0["unread"] <= sub0["acked"] or sub0["notice_id"] is not None:
        return None
    watcher_id = str(sub0["watcher"])
    for _ in range(3):
        live_row = db.get_live_session(watcher_id)
        target_sid = str(live_row["session_id"]) if live_row is not None else watcher_id
        target_wt = (
            str(live_row["worktree_id"])
            if live_row is not None
            and isinstance(live_row.get("worktree_id"), str)
            and live_row.get("worktree_id")
            else None
        )
        try:
            # Non-blocking guard acquisition (timeout=0.0) because StatusRuntime.run()
            # calls deliver_notice() on Bridge's event loop: if contended, leave pending
            # for the next sweep instead of stalling unrelated heartbeats/requests.
            with live_inbox_custody_guard(target_sid, timeout=0.0):
                with live_registration_guard(target_sid, target_wt, timeout=0.0):
                    recheck = db.get_live_session(watcher_id)
                    recheck_sid = str(recheck["session_id"]) if recheck is not None else watcher_id
                    if recheck_sid != target_sid:
                        continue
                    if (
                        live_end_fence_active(watcher_id)
                        or live_end_fence_active(target_sid)
                        or live_end_worktree_fence_active(target_wt)
                    ):
                        return None
                    return _deliver_notice_tx(
                        db, subscription_id, admission=admission, refusal=refusal,
                    )
        except TimeoutError:
            return None
    return None


def _deliver_notice_tx(
    db: Any, subscription_id: str, *, admission: Any = None, refusal: str | None = None,
) -> int | None:
    # Serialize the unread epoch, exact inbox admission and notice receipt in
    # one existing write transaction. Crash recovery cannot duplicate a steer,
    # and concurrent acknowledgements cannot admit an obsolete epoch.
    with db._runtime_transaction(write=True) as conn:
        sub = conn.execute(
            "SELECT * FROM bridge_status_subscriptions WHERE id=?", (subscription_id,),
        ).fetchone()
        if sub is None or sub["unread"] <= sub["acked"] or sub["notice_id"] is not None:
            return None
        epoch = conn.execute("SELECT epoch FROM bridge_status_meta").fetchone()[0]
        key = "status-notice:" + hashlib.sha256(
            f"{epoch}:{sub['generation']}:{sub['notice_epoch']}".encode(),
        ).hexdigest()
        pointer = f"/api/v1/status/subscriptions/{subscription_id}/feed"
        request = LiveMessageEnqueue(
            session_id=sub["watcher"], sender="bridge-status",
            body=f"Watched agents have unread status updates. Feed: {pointer}. "
                 "Read is cursor-neutral; explicitly acknowledge the feed to rearm notices.",
            now=time.time(), reply_to=None, kind="notify", delivery="steer",
            expected_session_id=sub["watcher"], idempotency_key=key,
            stale_seconds=LIVE_SESSION_STALE_SECONDS, report_duplicate=False,
            require_idle=False, exact_session=True,
        )
        replay = _duplicate(db, request, None, original_association=True)
        if replay is not None:
            message_id, error = replay
        else:
            try:
                selected = _enrolled_admission(db, conn, request, admission, refusal)
            except RuntimeCustodyError:
                conn.execute(
                    "UPDATE bridge_status_subscriptions SET notice_error='inbox_unavailable' WHERE id=?",
                    (subscription_id,),
                )
                return None
            message_id, error = _insert(db, request, selected, conn.execute)
            if message_id is not None:
                from .compatible_inbox import retain_message

                retain_message(conn, message_id)
        conn.execute(
            "UPDATE bridge_status_subscriptions SET notice_id=?,notice_error=? WHERE id=?",
            (message_id, error, subscription_id),
        )
        return message_id
