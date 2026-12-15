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
    except PRServiceUnavailableError:
        pass


def settle_unsettled_predecessors(
    svc: PRServiceClient,
    target: str,
    state: dict[str, Any],
    state_path: Any,
    *,
    deadline: float | None = None,
) -> None:
    """Always drain all outstanding deliveries, acknowledge, verify settled, then cancel."""
    unsettled = state.get("unsettled_predecessors")
    if not isinstance(unsettled, list) or not unsettled:
        return
    remaining: list[dict[str, Any]] = []
    for item in unsettled:
        if not isinstance(item, Mapping):
            continue
        pred_id = item.get("registration_id")
        ev_id = item.get("event_id") if isinstance(item.get("event_id"), str) else None
        if not isinstance(pred_id, str) or not pred_id:
            continue
        # Always drain delivered events even when an earlier page's event_id was saved,
        # because a subsequent page may have delivered further events before its reply was lost.
        try:
            page_cursor: int | None = None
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
                if not ev_page.get("more"):
                    drained_complete = True
                    break
            if not drained_complete:
                remaining.append({"registration_id": pred_id, "event_id": ev_id})
                continue
        except PRServiceHttpError as exc:
            if exc.code in {"repository_registration_not_found", "repository_history_gap"}:
                continue
            remaining.append({"registration_id": pred_id, "event_id": ev_id})
            continue
        except PRServiceUnavailableError:
            remaining.append({"registration_id": pred_id, "event_id": ev_id})
            continue
        if isinstance(ev_id, str) and ev_id:
            try:
                svc.acknowledge(
                    target, registration_id=pred_id, event_id=ev_id, deadline=deadline,
                )
            except PRServiceHttpError as exc:
                if exc.code not in {"repository_registration_not_found", "repository_history_gap"}:
                    remaining.append({"registration_id": pred_id, "event_id": ev_id})
                    continue
            except PRServiceUnavailableError:
                remaining.append({"registration_id": pred_id, "event_id": ev_id})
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
                remaining.append({"registration_id": pred_id, "event_id": ev_id})
                continue
        except PRServiceHttpError as exc:
            if exc.code == "repository_registration_not_found":
                continue
            remaining.append({"registration_id": pred_id, "event_id": ev_id})
            continue
        except PRServiceUnavailableError:
            remaining.append({"registration_id": pred_id, "event_id": ev_id})
            continue
        try:
            svc.cancel(target, registration_id=pred_id, deadline=deadline)
        except PRServiceUnavailableError:
            pass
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

    gap_reset = False
    try:
        sub = svc.subscribe(
            target, request_id=req_id, ttl=eff_ttl, after=eff_after, deadline=deadline,
        )
    except PRServiceHttpError as exc:
        if exc.code == "repository_history_gap" and eff_after is not None:
            req_id = f"dispatch:{emitter_id}:{uuid.uuid4().hex[:12]}"
            state["pending_subscribe"] = {"request_id": req_id, "ttl": ttl, "after": None}
            save_state(state_path, state)
            sub = svc.subscribe(
                target, request_id=req_id, ttl=ttl, after=None, deadline=deadline,
            )
            gap_reset = True
        else:
            raise

    reg_id, exp_int, sub_cursor = extract_subscription(sub, now=now, ttl=eff_ttl)
    state.pop("pending_subscribe", None)
    state["registration_id"] = reg_id
    state["request_id"] = req_id
    state["expires_at"] = exp_int
    if sub_cursor is not None and (gap_reset or state.get("cursor") is None):
        state["cursor"] = sub_cursor
    save_state(state_path, state)
    return reg_id, exp_int, sub_cursor, gap_reset
