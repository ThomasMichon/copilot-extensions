"""Versioned current-state/event extension of the existing ReplayStore envelope."""

from __future__ import annotations

import json
from typing import Any

from .repository_contract import (
    MAX_CACHE_BYTES, MAX_EVENTS, MAX_PENDING_RECONCILIATIONS, MAX_PULLS, MAX_REGISTRATIONS,
    MAX_TARGETS, RepositoryBackpressure, RepositoryIdentity, normalize_exclude_authors,
)

METADATA_RESERVE_BYTES = 1_048_576

def empty() -> dict[str, Any]:
    return {"repositories": [], "registrations": [], "events": [], "next_sequence": 1}


def _fields(value: object, names: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != set(names.split()):
        raise ValueError("invalid repository cache storage fields")
    return value


def _integer(value: object, minimum: int = 0) -> None:
    if type(value) is not int or value < minimum:
        raise ValueError("invalid repository cache integer")


def _facts_bytes_upper_bound(value: dict[str, Any]) -> int:
    """Cheap guaranteed upper bound on UTF-8 JSON bytes of a validated facts dict.

    Default ``json.dumps`` (``ensure_ascii=True``) encodes each string character
    to at most 12 bytes (UTF-16 surrogate pair ``\\uXXXX\\uXXXX`` for non-BMP
    code points); unbounded integer review IDs add at most
    ``bit_length // 3 + 2`` decimal bytes. When this upper bound is <= 65536,
    exact ``json.dumps`` is guaranteed <= 65536.
    """
    # Fixed key names + punctuation + scalar fields (provider, pr_state, shas, etc.)
    total = 512
    for key in ("head_sha", "base_ref", "base_sha", "checks_state", "title", "author", "updated_at"):
        text = value.get(key)
        if isinstance(text, str):
            total += len(text) * 12 + 4
    for review in value["reviews"]:
        total += 128
        rid = review.get("id")
        if isinstance(rid, int):
            total += rid.bit_length() // 3 + 2
        for field in ("state", "user", "commit_id", "submitted_at"):
            text = review.get(field)
            if isinstance(text, str):
                total += len(text) * 12 + 4
    for failure in value["check_failures"]:
        total += 96
        for field in ("name", "state", "source", "url"):
            text = failure.get(field)
            if isinstance(text, str):
                total += len(text) * 12 + 4
    fingerprints = value["fingerprints"]
    if fingerprints is not None:
        total += 128
        for part in fingerprints.values():
            total += len(part) * 12 + 4
    return total


def facts(value: object, *, activity: bool = False) -> None:
    value = _fields(value, "provider pr_state merged head_sha base_ref base_sha mergeable checks_state "
            "checks_complete title draft author reviews check_failures fingerprints" + (
                " reviews_complete updated_at" if activity else ""
            ))
    if activity and (
        value["reviews_complete"] is not None and type(value["reviews_complete"]) is not bool
        or value["updated_at"] is not None and not isinstance(value["updated_at"], str)
    ):
        raise ValueError("invalid normalized review coverage")
    if value["provider"] not in ("github", "gitea", "azure-devops") or value["pr_state"] not in ("open", "closed"):
        raise ValueError("invalid normalized provider or lifecycle")
    if any(type(value[name]) is not bool for name in ("merged", "draft")) or any(
        not isinstance(value[name], str)
        for name in ("head_sha", "base_ref", "checks_state", "title")
    ):
        raise ValueError("invalid normalized current facts")
    for name in ("mergeable", "checks_complete"):
        if value[name] is not None and type(value[name]) is not bool:
            raise ValueError("invalid normalized nullable evidence")
    for name in ("base_sha", "author"):
        if value[name] is not None and not isinstance(value[name], str):
            raise ValueError("invalid normalized nullable identity")
    if not isinstance(value["reviews"], list) or len(value["reviews"]) > 1000:
        raise ValueError("invalid normalized reviews")
    for review in value["reviews"]:
        _fields(review, "id state user commit_id dismissed" + (" submitted_at" if activity else ""))
        if activity and review["submitted_at"] is not None and not isinstance(review["submitted_at"], str):
            raise ValueError("invalid normalized review time")
        if review["id"] is not None:
            _integer(review["id"])
        if any(review[name] is not None and not isinstance(review[name], str)
               for name in ("state", "user", "commit_id")) or (
            review["dismissed"] is not None and type(review["dismissed"]) is not bool
        ):
            raise ValueError("invalid normalized review")
    if not isinstance(value["check_failures"], list) or len(value["check_failures"]) > 1000:
        raise ValueError("invalid normalized checks")
    for failure in value["check_failures"]:
        _fields(failure, "name state source url")
        if any(part is not None and not isinstance(part, str) for part in failure.values()):
            raise ValueError("invalid normalized check")
    fingerprints = value["fingerprints"]
    if fingerprints is not None:
        _fields(fingerprints, "votes approvals discussions policies gates")
        if any(not isinstance(part, str) or not part for part in fingerprints.values()):
            raise ValueError("invalid normalized fingerprints")
    if (
        _facts_bytes_upper_bound(value) > 65536
        and len(json.dumps(value, allow_nan=False).encode()) > 65536
    ):
        raise ValueError("normalized facts exceed byte bound")


def validate(
    value: object,
    namespace: str,
    *,
    version: int = 1,
    activity: bool = False,
    stale_reminders: bool = False,
) -> None:
    """Refuse foreign/newer state rather than silently rebuilding a projection."""
    value = _fields(value, "repositories registrations events next_sequence")
    _integer(value["next_sequence"], 1)
    limits = {"repositories": MAX_TARGETS, "registrations": MAX_REGISTRATIONS, "events": MAX_EVENTS}
    for name, limit in limits.items():
        if not isinstance(value[name], list) or len(value[name]) > limit:
            raise ValueError("repository cache capacity exceeded")
    targets: dict[str, str] = {}
    for row in value["repositories"]:
        has_pending = isinstance(row, dict) and "pending_reconciliations" in row
        has_deselected = isinstance(row, dict) and "deselected_reconciliations" in row
        has_terminal = isinstance(row, dict) and "terminal_reconciliations" in row
        _fields(
            row,
            "identity inventory pulls"
            + (" pending_reconciliations" if has_pending else "")
            + (" deselected_reconciliations" if has_deselected else "")
            + (" terminal_reconciliations" if has_terminal else ""),
        )
        identity = RepositoryIdentity.parse(row["identity"])
        if identity.namespace != namespace or identity.key in targets:
            raise ValueError("repository namespace mismatch or repeated target")
        targets[identity.key] = identity.provider
        coverage = row["inventory"]
        has_filter_rev = isinstance(coverage, dict) and "filter_revision" in coverage
        has_history_floor = isinstance(coverage, dict) and "history_floor" in coverage
        _fields(
            coverage,
            "outcome observed_at last_complete_at error pages"
            + (" filter_revision" if has_filter_rev else "")
            + (" history_floor" if has_history_floor else ""),
        )
        if has_filter_rev:
            frev = coverage["filter_revision"]
            if (
                not isinstance(frev, str)
                or not frev
                or len(frev) > 128
                or any(ord(ch) < 32 for ch in frev)
            ):
                raise ValueError("invalid inventory filter_revision")
        if has_history_floor:
            _integer(coverage["history_floor"], 1)
            if coverage["history_floor"] >= value["next_sequence"]:
                raise ValueError("invalid inventory history_floor")
        if coverage["outcome"] not in ("complete", "partial", "unavailable", "unknown"):
            raise ValueError("invalid inventory coverage")
        for field in ("observed_at", "last_complete_at"):
            if coverage[field] is not None:
                _integer(coverage[field])
        _integer(coverage["pages"])
        if not isinstance(coverage["error"], str) or len(coverage["error"]) > 128:
            raise ValueError("invalid inventory error")
        if not isinstance(row["pulls"], list) or len(row["pulls"]) > MAX_PULLS * 2:
            raise ValueError("repository current-state bound exceeded")
        numbers: set[int] = set()
        for pull in row["pulls"]:
            has_reconcile = isinstance(pull, dict) and "reconcile_pending" in pull
            _fields(
                pull,
                "number member departed_at observed_at error facts"
                + (" activity" if activity else "")
                + (" reconcile_pending" if has_reconcile else ""),
            )
            if has_reconcile and pull["reconcile_pending"] is not True:
                raise ValueError("invalid current-state reconcile_pending")
            _integer(pull["number"], 1)
            if pull["number"] in numbers or type(pull["member"]) is not bool:
                raise ValueError("invalid current-state membership")
            numbers.add(pull["number"])
            for field in ("departed_at", "observed_at"):
                if pull[field] is not None:
                    _integer(pull[field])
            if not isinstance(pull["error"], str) or len(pull["error"]) > 128:
                raise ValueError("invalid current-state error")
            if pull["facts"] is not None:
                facts(pull["facts"], activity=activity)
            if activity:
                from .repository_activity import validate as validate_activity
                validate_activity(pull["activity"], pull["observed_at"])
        pending_set: set[int] = set()
        if has_pending:
            pending_rows = row["pending_reconciliations"]
            if (
                not isinstance(pending_rows, list)
                or not pending_rows
                or len(pending_rows) > MAX_PENDING_RECONCILIATIONS
            ):
                raise ValueError("invalid repository pending_reconciliations")
            prev_pending = 0
            for pending_num in pending_rows:
                _integer(pending_num, 1)
                if pending_num <= prev_pending or pending_num in numbers:
                    raise ValueError("invalid repository pending_reconciliations entry")
                prev_pending = pending_num
                pending_set.add(pending_num)
        deselected_set: set[int] = set()
        if has_deselected:
            deselected_rows = row["deselected_reconciliations"]
            if (
                not isinstance(deselected_rows, list)
                or not deselected_rows
                or len(deselected_rows) > MAX_PENDING_RECONCILIATIONS
            ):
                raise ValueError("invalid repository deselected_reconciliations")
            prev_deselected = 0
            for item in deselected_rows:
                item = _fields(item, "number observed_at head_sha base_sha")
                _integer(item["number"], 1)
                _integer(item["observed_at"])
                if (
                    item["number"] <= prev_deselected
                    or item["number"] in numbers
                    or item["number"] in pending_set
                ):
                    raise ValueError("invalid repository deselected_reconciliations entry")
                if (
                    not isinstance(item["head_sha"], str)
                    or len(item["head_sha"]) > 256
                    or (
                        item["base_sha"] is not None
                        and (not isinstance(item["base_sha"], str) or len(item["base_sha"]) > 256)
                    )
                ):
                    raise ValueError("invalid repository deselected_reconciliations sha")
                prev_deselected = item["number"]
                deselected_set.add(item["number"])
        if has_terminal:
            terminal_rows = row["terminal_reconciliations"]
            if (
                not isinstance(terminal_rows, list)
                or not terminal_rows
                or len(terminal_rows) > MAX_PENDING_RECONCILIATIONS
            ):
                raise ValueError("invalid repository terminal_reconciliations")
            prev_terminal = 0
            for item in terminal_rows:
                item = _fields(item, "number observed_at pr_state merged head_sha base_sha")
                _integer(item["number"], 1)
                _integer(item["observed_at"])
                if (
                    item["number"] <= prev_terminal
                    or item["number"] in numbers
                    or item["number"] in pending_set
                    or item["number"] in deselected_set
                ):
                    raise ValueError("invalid repository terminal_reconciliations entry")
                if (
                    item["pr_state"] not in ("open", "closed")
                    or type(item["merged"]) is not bool
                    or not (item["merged"] is True or item["pr_state"] == "closed")
                ):
                    raise ValueError("invalid repository terminal_reconciliations state")
                if (
                    not isinstance(item["head_sha"], str)
                    or len(item["head_sha"]) > 256
                    or (
                        item["base_sha"] is not None
                        and (not isinstance(item["base_sha"], str) or len(item["base_sha"]) > 256)
                    )
                ):
                    raise ValueError("invalid repository terminal_reconciliations sha")
                prev_terminal = item["number"]
    registrations: set[str] = set()
    for row in value["registrations"]:
        _fields(row, "registration_id request_id consumer target expires_at acknowledged cancelled" + (
            " request delivered acknowledged_event" if version == 2 else ""
        ))
        if any(not isinstance(row[name], str) or not 1 <= len(row[name]) <= 128 for name in (
            "registration_id", "request_id", "consumer", "target",
        )) or row["target"] not in targets or row["registration_id"] in registrations:
            raise ValueError("invalid continuing registration")
        registrations.add(row["registration_id"])
        _integer(row["expires_at"], 1)
        _integer(row["acknowledged"])
        if row["acknowledged"] >= value["next_sequence"] or type(row["cancelled"]) is not bool:
            raise ValueError("invalid continuing cursor")
        if version == 2:
            bounded = isinstance(row["request"], dict) and "not_after" in row["request"]
            filtered = isinstance(row["request"], dict) and "exclude_authors" in row["request"]
            _fields(
                row["request"],
                "after ttl"
                + (" not_after" if bounded else "")
                + (" exclude_authors" if filtered else ""),
            )
            after = row["request"]["after"]
            if after is not None:
                _integer(after)
            _integer(row["request"]["ttl"], 1)
            if row["request"]["ttl"] > 86400:
                raise ValueError("invalid continuing request lifetime")
            if bounded:
                cutoff = row["request"]["not_after"]
                _integer(cutoff, 1)
                if cutoff > 2**53 - 1 or row["expires_at"] > cutoff:
                    raise ValueError("invalid continuing request cutoff")
            if filtered:
                raw_excluded = row["request"]["exclude_authors"]
                normalized_excluded = normalize_exclude_authors(raw_excluded, targets[row["target"]])
                if not normalized_excluded or raw_excluded != list(normalized_excluded):
                    raise ValueError("invalid continuing request exclude_authors")
            _integer(row["delivered"])
            if not row["acknowledged"] <= row["delivered"] < value["next_sequence"] or (
                row["acknowledged_event"] is not None and (
                    not isinstance(row["acknowledged_event"], str) or len(row["acknowledged_event"]) != 32
                )
            ):
                raise ValueError("invalid continuing delivery position")
    previous = 0
    for row in value["events"]:
        _fields(row, "sequence event_id target number kind facts")
        _integer(row["sequence"], 1)
        if row["sequence"] <= previous or row["sequence"] >= value["next_sequence"]:
            raise ValueError("invalid durable event ordering")
        previous = row["sequence"]
        allowed_kinds = (
            "baseline", "entry", "change", "departure", "terminal", "coverage",
            *(("stale_reminder_due",) if stale_reminders else ()),
        )
        if (
            row["target"] not in targets or row["kind"] not in allowed_kinds
            or not isinstance(row["event_id"], str) or len(row["event_id"]) != 32
            or row["facts"] is not None and not isinstance(row["facts"], dict)
        ):
            raise ValueError("invalid durable repository event")
        if row["number"] is not None:
            _integer(row["number"], 1)
        if row["kind"] == "stale_reminder_due":
            if row["number"] is None or row["facts"] is None:
                raise ValueError("invalid stale_reminder_due event")
            from .repository_stale_reminders import validate_event_facts
            validate_event_facts(row["facts"])
        elif row["facts"] is not None:
            if row["kind"] == "coverage":
                _fields(row["facts"], "outcome error")
                if row["facts"]["outcome"] not in ("complete", "partial", "unavailable") or (
                    not isinstance(row["facts"]["error"], str)
                ):
                    raise ValueError("invalid inventory status event")
            else:
                facts(row["facts"], activity=activity)
    if not fits(value, version=version):
        raise RepositoryBackpressure("repository cache byte capacity exceeded")


def encoded_sizes(value: dict[str, Any]) -> tuple[int, int]:
    total = len(json.dumps(value, allow_nan=False).encode())
    regs = len(json.dumps(value["registrations"], allow_nan=False).encode())
    payload = total - regs + 2  # empty list "[]" is 2 bytes
    return total, payload


def sizes_fit(total: int, payload: int, *, version: int = 1) -> bool:
    return total <= MAX_CACHE_BYTES and payload <= MAX_CACHE_BYTES - (
        METADATA_RESERVE_BYTES if version == 2 else 0
    )


def fits(value: dict[str, Any], *, version: int = 1) -> bool:
    return sizes_fit(*encoded_sizes(value), version=version)
