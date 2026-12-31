"""Durable subscription state, renewal, and predecessor settlement for PR-service reviewer."""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from typing import Any

from ..pr_service_client import (
    PRServiceClient,
    PRServiceHttpError,
    PRServiceUnavailableError,
)

MAX_PAGES = 50


def load_state(path: Any) -> dict[str, Any]:
    if not path.exists():
        return {"version": 1, "steered": {}, "pending_steers": {}, "unsettled_predecessors": []}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": 1, "steered": {}, "pending_steers": {}, "unsettled_predecessors": []}
    if not isinstance(doc, dict) or doc.get("version") != 1:
        return {"version": 1, "steered": {}, "pending_steers": {}, "unsettled_predecessors": []}
    if not isinstance(doc.get("steered"), dict):
        doc["steered"] = {}
    if not isinstance(doc.get("pending_steers"), dict):
        doc["pending_steers"] = {}
    if not isinstance(doc.get("unsettled_predecessors"), list):
        doc["unsettled_predecessors"] = []
    return doc


def save_state(path: Any, state: Mapping[str, Any]) -> None:
    from . import emitter

    emitter._write_receipt_lines(path, [json.dumps(state, sort_keys=True, allow_nan=False)])


def extract_subscription(
    sub: Mapping[str, Any], *, now: int, ttl: int,
) -> tuple[str, int, int | None]:
    inner = sub.get("subscription")
    row = inner if isinstance(inner, Mapping) else sub
    reg_id = row.get("registration_id")
    if not isinstance(reg_id, str) or not reg_id:
        raise PRServiceUnavailableError("invalid_subscription_response")
    expires_at = row.get("expires_at")
    exp_int = int(expires_at) if type(expires_at) is int else (now + ttl)
    cursor: int | None = None
    if type(row.get("acknowledged")) is int:
        cursor = int(row["acknowledged"])
    elif isinstance(sub.get("baseline"), Mapping) and type(sub["baseline"].get("cursor")) is int:
        cursor = int(sub["baseline"]["cursor"])
    elif type(sub.get("cursor")) is int:
        cursor = int(sub["cursor"])
    return reg_id, exp_int, cursor


def retire_or_park_predecessor(
    svc: PRServiceClient,
    target: str,
    state: dict[str, Any],
    state_path: Any,
    *,
    deadline: float | None = None,
) -> None:
    """Keep unsettled or unverified predecessor registrations; cancel only confirmed-settled ones."""
    prev_reg = state.get("registration_id")
    if not isinstance(prev_reg, str) or not prev_reg:
        return

    def _park(event_id: str | None) -> None:
        unsettled: list[dict[str, Any]] = state.setdefault("unsettled_predecessors", [])
        if not any(
            isinstance(item, Mapping) and item.get("registration_id") == prev_reg
            for item in unsettled
        ):
            unsettled.append({"registration_id": prev_reg, "event_id": event_id})
        state.pop("unacked_event_id", None)
        save_state(state_path, state)

    unacked = state.get("unacked_event_id")
    if isinstance(unacked, str) and unacked:
        _park(unacked)
        return
    try:
        inspected = svc.inspect(target, registration_id=prev_reg, deadline=deadline)
        sub_row = inspected.get("subscription") if isinstance(inspected, Mapping) else None
        if not isinstance(sub_row, Mapping):
            _park(None)
            return
        delivered = sub_row.get("delivered")
        acked = sub_row.get("acknowledged")
        if type(delivered) is not int or type(acked) is not int or delivered > acked:
            _park(None)
            return
    except PRServiceHttpError as exc:
        if exc.code == "repository_registration_not_found":
            return
        _park(None)
        return
    except PRServiceUnavailableError:
        _park(None)
        return
    try:
        svc.cancel(target, registration_id=prev_reg, deadline=deadline)
    except PRServiceHttpError as exc:
        if exc.code != "repository_registration_not_found":
            _park(None)
    except PRServiceUnavailableError:
        _park(None)


def _predecessor_entry(
    pred_id: str,
    ev_id: str | None,
    after: int | None,
    acked_ev_id: str | None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {"registration_id": pred_id, "event_id": ev_id}
    if after is not None:
        entry["after"] = after
    if acked_ev_id is not None:
        entry["acked_event_id"] = acked_ev_id
    return entry


def settle_unsettled_predecessors(
    svc: PRServiceClient,
    target: str,
    state: dict[str, Any],
    state_path: Any,
    *,
    deadline: float | None = None,
) -> None:
    """Incrementally drain & acknowledge reconciled predecessor prefixes, verify settled, then cancel."""
    raw_unsettled = state.get("unsettled_predecessors")
    if not isinstance(raw_unsettled, list) or not raw_unsettled:
        return
    items = [dict(item) for item in raw_unsettled if isinstance(item, Mapping)]
    if not items:
        return
    remaining: list[dict[str, Any]] = []

    def _persist_progress(
        idx: int,
        pred_id: str,
        ev_id: str | None,
        after: int | None,
        acked_ev_id: str | None,
    ) -> None:
        state["unsettled_predecessors"] = [
            *remaining,
            _predecessor_entry(pred_id, ev_id, after, acked_ev_id),
            *items[idx + 1 :],
        ]
        save_state(state_path, state)

    for idx, item in enumerate(items):
        pred_id = item.get("registration_id")
        ev_id = item.get("event_id") if isinstance(item.get("event_id"), str) and item["event_id"] else None
        page_cursor: int | None = item.get("after") if type(item.get("after")) is int else None
        acked_ev_id = (
            item.get("acked_event_id")
            if isinstance(item.get("acked_event_id"), str) and item["acked_event_id"]
            else None
        )
        if not isinstance(pred_id, str) or not pred_id:
            continue

        # Flush any previously drained but unacknowledged prefix before fetching further pages.
        if ev_id is not None and ev_id != acked_ev_id:
            try:
                svc.acknowledge(
                    target, registration_id=pred_id, event_id=ev_id, deadline=deadline,
                )
                acked_ev_id = ev_id
                _persist_progress(idx, pred_id, ev_id, page_cursor, acked_ev_id)
            except PRServiceHttpError as exc:
                if exc.code in {"repository_registration_not_found", "repository_history_gap"}:
                    continue
                remaining.append(_predecessor_entry(pred_id, ev_id, page_cursor, acked_ev_id))
                continue
            except PRServiceUnavailableError:
                remaining.append(_predecessor_entry(pred_id, ev_id, page_cursor, acked_ev_id))
                continue

        # Drain pages from the persisted resumable cursor, acknowledging each reconciled prefix
        # immediately so deadline- or page-limited ticks make monotonic forward progress.
        try:
            drained_complete = False
            for _ in range(MAX_PAGES):
                ev_page = svc.events(
                    target,
                    registration_id=pred_id,
                    after=page_cursor,
                    limit=16,
                    deadline=deadline,
                )
                raw_evs = ev_page.get("events")
                if isinstance(raw_evs, list) and raw_evs:
                    last_ev = raw_evs[-1]
                    if isinstance(last_ev, Mapping):
                        if isinstance(last_ev.get("event_id"), str) and last_ev["event_id"]:
                            ev_id = last_ev["event_id"]
                        if type(last_ev.get("sequence")) is int:
                            page_cursor = int(last_ev["sequence"])
                    _persist_progress(idx, pred_id, ev_id, page_cursor, acked_ev_id)
                    if ev_id is not None and ev_id != acked_ev_id:
                        svc.acknowledge(
                            target, registration_id=pred_id, event_id=ev_id, deadline=deadline,
                        )
                        acked_ev_id = ev_id
                        _persist_progress(idx, pred_id, ev_id, page_cursor, acked_ev_id)
                if not ev_page.get("more"):
                    drained_complete = True
                    break
            if not drained_complete:
                remaining.append(_predecessor_entry(pred_id, ev_id, page_cursor, acked_ev_id))
                continue
        except PRServiceHttpError as exc:
            if exc.code == "repository_registration_not_found":
                continue
            if exc.code == "repository_history_gap":
                if page_cursor is not None:
                    # Persisted cursor fell behind retention; retry from server retained head.
                    remaining.append(_predecessor_entry(pred_id, ev_id, None, acked_ev_id))
                continue
            if (
                exc.status == 400
                and exc.code == "invalid_repository_request"
                and page_cursor is not None
            ):
                # Persisted cursor fell outside [acknowledged, delivered]; retry from server acknowledged cursor.
                remaining.append(_predecessor_entry(pred_id, ev_id, None, acked_ev_id))
                continue
            remaining.append(_predecessor_entry(pred_id, ev_id, page_cursor, acked_ev_id))
            continue
        except PRServiceUnavailableError:
            remaining.append(_predecessor_entry(pred_id, ev_id, page_cursor, acked_ev_id))
            continue

        # Confirm remotely that delivered <= acknowledged before cancelling and forgetting.
        try:
            inspected = svc.inspect(target, registration_id=pred_id, deadline=deadline)
            sub_row = inspected.get("subscription") if isinstance(inspected, Mapping) else None
            if (
                not isinstance(sub_row, Mapping)
                or type(sub_row.get("delivered")) is not int
                or type(sub_row.get("acknowledged")) is not int
                or sub_row["delivered"] > sub_row["acknowledged"]
            ):
                remaining.append(_predecessor_entry(pred_id, ev_id, page_cursor, acked_ev_id))
                continue
        except PRServiceHttpError as exc:
            if exc.code == "repository_registration_not_found":
                continue
            remaining.append(_predecessor_entry(pred_id, ev_id, page_cursor, acked_ev_id))
            continue
        except PRServiceUnavailableError:
            remaining.append(_predecessor_entry(pred_id, ev_id, page_cursor, acked_ev_id))
            continue
        try:
            svc.cancel(target, registration_id=pred_id, deadline=deadline)
        except PRServiceHttpError as exc:
            if exc.code != "repository_registration_not_found":
                remaining.append(_predecessor_entry(pred_id, ev_id, page_cursor, acked_ev_id))
        except PRServiceUnavailableError:
            remaining.append(_predecessor_entry(pred_id, ev_id, page_cursor, acked_ev_id))
    state["unsettled_predecessors"] = remaining
    save_state(state_path, state)


def subscribe_durable(
    svc: PRServiceClient,
    target: str,
    *,
    emitter_id: str,
    ttl: int,
    after: int | None,
    now: int,
    state: dict[str, Any],
    state_path: Any,
    deadline: float | None = None,
) -> tuple[str, int, int | None, bool]:
    """Persist subscription request intent before sending and checkpoint immediately on return."""
    retire_or_park_predecessor(svc, target, state, state_path, deadline=deadline)
    pending = state.get("pending_subscribe")
    gap_reset = False
    if (
        isinstance(pending, Mapping)
        and isinstance(pending.get("request_id"), str)
        and pending["request_id"]
        and type(pending.get("ttl")) is int
        and pending.get("after") in (None, after)
    ):
        req_id = str(pending["request_id"])
        eff_ttl = int(pending["ttl"])
        eff_after = pending.get("after") if type(pending.get("after")) is int else None
        gap_reset = bool(pending.get("gap_reset")) or (after is not None and eff_after is None)
    else:
        req_id = f"dispatch:{emitter_id}:{uuid.uuid4().hex[:12]}"
        eff_ttl = ttl
        eff_after = after
        state["pending_subscribe"] = {
            "request_id": req_id,
            "ttl": eff_ttl,
            "after": eff_after,
        }
        save_state(state_path, state)

    try:
        sub = svc.subscribe(
            target, request_id=req_id, ttl=eff_ttl, after=eff_after, deadline=deadline,
        )
    except PRServiceHttpError as exc:
        if exc.code == "repository_history_gap" and eff_after is not None:
            req_id = f"dispatch:{emitter_id}:{uuid.uuid4().hex[:12]}"
            state["pending_subscribe"] = {
                "request_id": req_id,
                "ttl": ttl,
                "after": None,
                "gap_reset": True,
            }
            save_state(state_path, state)
            sub = svc.subscribe(
                target, request_id=req_id, ttl=ttl, after=None, deadline=deadline,
            )
            gap_reset = True
        else:
            raise

    reg_id, exp_int, sub_cursor = extract_subscription(sub, now=now, ttl=eff_ttl)
    prev_reg = state.get("registration_id")
    state.pop("pending_subscribe", None)
    if prev_reg != reg_id:
        state.pop("events_cursor", None)
        state.pop("unacked_event_id", None)
    state["registration_id"] = reg_id
    state["request_id"] = req_id
    state["expires_at"] = exp_int
    if sub_cursor is not None and (gap_reset or state.get("cursor") is None):
        state["cursor"] = sub_cursor
    save_state(state_path, state)
    return reg_id, exp_int, sub_cursor, gap_reset
