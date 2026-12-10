"""Process-independent subscriber state, including immutable fired payloads."""

from __future__ import annotations

import copy
import threading
import time
from typing import TYPE_CHECKING, Any

from .watch_contract import ALL_TRANSITIONS, Baseline
from .watch_notification import (
    ACKNOWLEDGED_NOTIFICATIONS, LEGACY_CALLBACK_CWD, positive_seconds, validate_notify,
    validate_pending,
)
from .watch_storage import VersionedSubscriptions

if TYPE_CHECKING:
    from .watch_registry import Subscriber, WatchKey


class RegistryState:
    _lock: threading.Lock
    _subscribers: dict[WatchKey, dict[str, Subscriber]]

    def snapshot_state(self) -> list[dict[str, Any]]:
        with self._lock:
            now = time.monotonic()
            out = []
            for key, bucket in self._subscribers.items():
                for sub in bucket.values():
                    entry = {
                        "repo": key.repo, "number": key.number,
                        "subscriber_id": sub.subscriber_id, "until": list(sub.until),
                        "notify": sub.notify,
                        "baseline": (
                            {name: getattr(sub.baseline, name) for name in (
                                "merged", "closed", "review_decision", "mergeable", "checks_state",
                            )} if sub.baseline is not None else None
                        ),
                        "remaining_timeout": (
                            max(0.0, sub.deadline - now) if sub.deadline is not None else None
                        ),
                    }
                    if sub.acknowledged:
                        entry.update(
                            notification_protocol=ACKNOWLEDGED_NOTIFICATIONS,
                            registration_id=sub.registration_id, pending=sub.pending,
                            deadline_at=sub.deadline_at,
                        )
                    elif sub.callback_context:
                        entry["notification_protocol"] = LEGACY_CALLBACK_CWD
                    if sub.delivery_mode == "pull":
                        entry["delivery_mode"] = "pull"
                        if not key.worktrees_command:
                            entry["pull_baseline"] = (
                                {"head_sha": sub.baseline.head_sha,
                                 "fingerprints": sub.baseline.fingerprints}
                                if sub.baseline is not None else None
                            )
                    if key.worktrees_command:
                        entry.update(
                            worktrees_command=key.worktrees_command,
                            target_id=sub.target_id,
                            native_baseline=(
                                {"head_sha": sub.baseline.head_sha,
                                 "fingerprints": sub.baseline.fingerprints}
                                if sub.baseline is not None else None
                            ),
                        )
                    elif (
                        sub.delivery_mode != "pull" and sub.baseline is not None
                        and sub.baseline.head_sha is not None
                    ):
                        entry["baseline_head_sha"] = sub.baseline.head_sha
                    if sub.continuous:
                        entry.update(
                            continuous=True, queued=sub.queued,
                            terminal_observed=sub.terminal_observed,
                        )
                    out.append(entry)
            return copy.deepcopy(out)

    def restore_state(
        self, entries: list[dict[str, Any]], *, strict: bool = False,
        allow_callback_cwd: bool = False,
    ) -> int:
        from .watch_registry import Subscriber, WatchKey

        storage_ids: tuple[str, ...] | None = None
        allow_cwd = allow_callback_cwd
        if isinstance(entries, VersionedSubscriptions):
            storage_ids = entries.storage_ids
            allow_cwd = allow_cwd or entries.allow_callback_cwd
        seen_storage_ids: set[str] = set()
        if storage_ids is not None:
            for sid in storage_ids:
                if not isinstance(sid, str) or not sid.strip() or "\0" in sid:
                    raise ValueError("invalid persisted watch subscription storage identity")
                if sid in seen_storage_ids:
                    raise ValueError("duplicate persisted watch subscription storage identity")
                seen_storage_ids.add(sid)

        restored = 0
        identities = set()
        with self._lock:
            for idx, entry in enumerate(entries):
                durable_collision = False
                protocol = entry.get("notification_protocol") if isinstance(entry, dict) else None
                legacy_cwd = protocol == LEGACY_CALLBACK_CWD
                has_cwd = (
                    isinstance(entry, dict)
                    and isinstance(entry.get("notify"), dict)
                    and "cwd" in entry["notify"]
                )
                has_ack_fields = isinstance(entry, dict) and any(
                    field in entry for field in (
                        "pending", "registration_id", "deadline_at", "continuous", "queued",
                        "native_baseline", "worktrees_command", "delivery_mode", "pull_baseline",
                    )
                )
                opted_in = isinstance(entry, dict) and (
                    protocol == ACKNOWLEDGED_NOTIFICATIONS
                    or has_ack_fields
                    or ("notification_protocol" in entry and not legacy_cwd)
                )
                try:
                    if not isinstance(entry, dict):
                        raise ValueError("invalid registration")
                    if strict and (
                        not isinstance(entry, dict)
                        or any(
                            not isinstance(entry.get(field), str) or not entry[field].strip()
                            for field in ("repo", "subscriber_id")
                        )
                        or type(entry.get("number")) is not int or entry["number"] <= 0
                        or not isinstance(entry.get("until"), list) or not entry["until"]
                        or any(value not in ALL_TRANSITIONS for value in entry["until"])
                        or not isinstance(entry.get("notify", {}), dict)
                    ):
                        raise ValueError("invalid registration")
                    if legacy_cwd:
                        if not allow_cwd:
                            raise ValueError("legacy callback cwd requires isolated v2 state")
                        if has_ack_fields:
                            raise ValueError("legacy callback cwd cannot carry acknowledged state")
                    if opted_in and protocol != ACKNOWLEDGED_NOTIFICATIONS:
                        raise ValueError("unsupported notification protocol")
                    if opted_in and any(
                        not isinstance(entry.get(field), str) or not entry[field].strip()
                        for field in ("repo", "subscriber_id", "registration_id")
                    ):
                        raise ValueError("invalid acknowledged identity")
                    command = entry.get("worktrees_command", "")
                    if not isinstance(command, str):
                        raise ValueError("invalid native command")
                    if command:
                        from pathlib import Path

                        if not Path(command).is_absolute() or "\0" in command:
                            raise ValueError("invalid native command")
                    if "native_baseline" in entry and not command:
                        raise ValueError("native baseline requires an attributed source")
                    key = WatchKey(
                        repo=str(entry["repo"]), number=int(entry["number"]),
                        worktrees_command=command,
                    )
                    baseline = entry.get("baseline")
                    if (opted_in or strict or legacy_cwd) and baseline is not None:
                        if (
                            not isinstance(baseline, dict)
                            or set(baseline) != {
                                "merged", "closed", "review_decision", "mergeable", "checks_state",
                            }
                            or any(type(baseline[field]) is not bool for field in ("merged", "closed"))
                            or any(
                                baseline[field] is not None and not isinstance(baseline[field], str)
                                for field in ("review_decision", "mergeable", "checks_state")
                            )
                        ):
                            raise ValueError("invalid acknowledged baseline")
                    sub = Subscriber(
                        subscriber_id=str(entry["subscriber_id"]), until=tuple(entry["until"]),
                        notify=dict(entry.get("notify") or {}),
                        baseline=Baseline(**baseline) if baseline is not None else None,
                        acknowledged=opted_in,
                        callback_context=legacy_cwd,
                    )
                    if storage_ids is not None:
                        sub.storage_id = storage_ids[idx]
                    mode = entry.get("delivery_mode", "callback")
                    if mode not in ("callback", "pull") or (
                        mode == "pull" and (not opted_in or sub.notify)
                    ):
                        raise ValueError("invalid persisted delivery mode")
                    sub.delivery_mode = mode
                    if "baseline_head_sha" in entry:
                        head = entry["baseline_head_sha"]
                        if (
                            command or mode == "pull" or sub.baseline is None
                            or baseline is None
                            or head is not None and not isinstance(head, str)
                        ):
                            raise ValueError("invalid persisted baseline head")
                        sub.baseline = Baseline(**baseline, head_sha=head)
                    if command:
                        if not isinstance(entry.get("target_id"), str) or not entry["target_id"]:
                            raise ValueError("native registration requires a bound target")
                        sub.target_id = entry["target_id"]
                    if "pull_baseline" in entry and (mode != "pull" or command):
                        raise ValueError("pull baseline requires pull delivery without a command")
                    if mode == "pull" and not command and (
                        "pull_baseline" not in entry
                        or (baseline is None) != (entry["pull_baseline"] is None)
                    ):
                        raise ValueError("missing or inconsistent pull baseline")
                    extended = entry.get("native_baseline" if command else "pull_baseline")
                    if extended is not None:
                        if (
                            sub.baseline is None
                            or baseline is None
                            or not isinstance(extended, dict)
                            or set(extended) != {"head_sha", "fingerprints"}
                            or extended["head_sha"] is not None
                            and not isinstance(extended["head_sha"], str)
                            or not isinstance(extended["fingerprints"], dict)
                            or any(
                                name not in (
                                    "votes", "approvals", "discussions", "policies", "gates", "readiness",
                                )
                                or not isinstance(value, str)
                                for name, value in extended["fingerprints"].items()
                            )
                        ):
                            raise ValueError("invalid extended watch baseline")
                        sub.baseline = Baseline(**baseline, **extended)
                    continuous = entry.get("continuous", False)
                    if type(continuous) is not bool or continuous and not (opted_in and command):
                        raise ValueError("invalid continuous registration")
                    sub.continuous = continuous
                    if not continuous and ("queued" in entry or "terminal_observed" in entry):
                        raise ValueError("continuous state cannot downgrade a queued event")
                    if continuous:
                        if type(entry.get("terminal_observed")) is not bool:
                            raise ValueError("invalid terminal observation")
                        sub.terminal_observed = entry["terminal_observed"]
                        sub.queued = copy.deepcopy(entry.get("queued"))
                    if legacy_cwd:
                        sub.notify = validate_notify(
                            sub.notify, False, callback_cwd=True, require_existing_cwd=False,
                        )
                        sub.callback_context = True
                    elif strict and mode == "callback" and not opted_in:
                        sub.notify = validate_notify(sub.notify, False, callback_cwd=False)
                    elif not opted_in and isinstance(sub.notify, dict) and "cwd" in sub.notify:
                        raise ValueError("notify cwd requires explicit callback context protocol")
                    if opted_in:
                        if "deadline_at" not in entry:
                            raise ValueError("missing acknowledged deadline")
                        sub.registration_id = entry["registration_id"]
                        if (
                            not isinstance(sub.registration_id, str) or not sub.registration_id
                            or not sub.subscriber_id or not key.repo
                            or type(entry["number"]) is not int or key.number <= 0
                            or not sub.until or any(t not in ALL_TRANSITIONS for t in sub.until)
                        ):
                            raise ValueError("invalid registration")
                        if sub.registration_id in identities:
                            raise ValueError("duplicate registration identity")
                        identities.add(sub.registration_id)
                        if mode == "callback":
                            has_cwd = isinstance(sub.notify, dict) and "cwd" in sub.notify
                            if has_cwd and not allow_cwd:
                                raise ValueError("notify cwd requires isolated v2 state")
                            sub.notify = validate_notify(
                                sub.notify, True, callback_cwd=allow_cwd,
                                require_existing_cwd=False,
                            )
                            sub.callback_context = has_cwd
                        sub.pending = copy.deepcopy(entry.get("pending"))
                        if sub.pending is not None:
                            validate_pending(sub.pending, key, sub)
                        if sub.queued is not None:
                            if sub.pending is None:
                                raise ValueError("queued event requires pending delivery")
                            validate_pending(sub.queued, key, sub)
                            if sub.queued["event_id"] == sub.pending["event_id"]:
                                raise ValueError("queued event must have its own identity")
                        if sub.terminal_observed and not any(
                            event is not None and (
                                event["payload"]["timed_out"]
                                or event["payload"].get("merged")
                                or event["payload"].get("pr_state") == "closed"
                            ) for event in (sub.pending, sub.queued)
                        ):
                            raise ValueError("terminal observation requires a final event")
                    remaining = entry.get("remaining_timeout")
                    if opted_in and entry["deadline_at"] is None and remaining is not None:
                        raise ValueError("inconsistent acknowledged deadline")
                    if opted_in and entry.get("deadline_at") is not None:
                        sub.deadline_at = positive_seconds(entry["deadline_at"])
                        remaining = max(0.0, sub.deadline_at - time.time())
                    if remaining is not None:
                        if (opted_in or strict or legacy_cwd) and remaining != 0:
                            positive_seconds(remaining)
                        elif (opted_in or strict or legacy_cwd) and (type(remaining) not in (int, float)):
                            raise ValueError("invalid timeout")
                        sub.deadline = time.monotonic() + float(remaining)
                    bucket = self._subscribers.setdefault(key, {})
                    if sub.subscriber_id in bucket and (
                        opted_in or strict or legacy_cwd or bucket[sub.subscriber_id].acknowledged
                    ):
                        durable_collision = True
                        raise ValueError("duplicate registration")
                    bucket[sub.subscriber_id] = sub
                    restored += 1
                except (KeyError, TypeError, ValueError, OverflowError):
                    if strict:
                        raise ValueError("invalid persisted watch subscription") from None
                    if opted_in or legacy_cwd or has_cwd or durable_collision:
                        raise ValueError("invalid persisted acknowledged subscription") from None
            return restored
