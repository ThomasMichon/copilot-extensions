"""Explicit generation-three population state in the existing ReplayStore envelope."""

from __future__ import annotations

from collections.abc import Callable
import json
import math
import re
from typing import Any, TypedDict, cast

from pr_filters import Expression

from .repository_contract import (
    MAX_CACHE_BYTES, MAX_EVENTS, MAX_PULLS, MAX_REGISTRATIONS, MAX_TARGETS,
    RepositoryBackpressure, RepositoryIdentity,
)
from .repository_state import _fields as _legacy_fields, _integer as _legacy_integer

Document = dict[str, Any]
Checkpoint = Callable[[], None]


class Authority(TypedDict):
    expires_at: int
    checkpoint: Checkpoint | None


_fields = cast(Callable[[object, str], None], _legacy_fields)


def _integer(value: object, minimum: int = 0) -> None:
    cast(Callable[[object, int], None], _legacy_integer)(value, minimum)

METADATA_RESERVE_BYTES = 1_048_576
BASELINE_BYTES = 1_000_000
FACT_FIELDS = "repo from assigned created_at activity_at tags publication"
FACT_FIELDS_V4 = FACT_FIELDS + " assigned_groups"
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

def release_inactive(state: Document, now: int) -> None:
    for row in state["registrations"]:
        if row["cancelled"] or row["expires_at"] <= now:
            row["members"] = []
            row["projected"] = {}
            row["pending_removals"] = []
    for repository in state["repositories"]:
        key = RepositoryIdentity.parse(repository["identity"]).key
        active = [row for row in state["registrations"] if row["target"] == key
                  and not row["cancelled"] and row["expires_at"] > now]
        if not active:
            repository["pulls"] = []


def text(value: object) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 128 or any(ord(c) < 32 for c in value):
        raise ValueError("invalid filtered identity")
    return value


def event_id(value: object) -> None:
    if not isinstance(value, str) or re.fullmatch(r"[a-f0-9]{32}", value) is None:
        raise ValueError("invalid filtered event identity")


def facts(value: Document, identity: RepositoryIdentity, *, native_groups: bool = False) -> None:
    _fields(value, FACT_FIELDS_V4 if native_groups else FACT_FIELDS)
    if value["repo"] != identity.repo:
        raise ValueError("population facts differ from admitted repository")
    list_fields = ("from", "assigned", "assigned_groups", "tags") if native_groups else ("from", "assigned", "tags")
    for name in list_fields:
        items = value[name]
        if items is not None and (
            not isinstance(items, list) or len(items) > 1000
            or any(not isinstance(item, str) or not item or len(item) > 256 for item in items)
            or len(set(items)) != len(items)
            or (name == "assigned_groups" and any(_UUID_RE.fullmatch(item) is None for item in items))
        ):
            raise ValueError("invalid population identities/tags")
    for name in ("created_at", "activity_at"):
        value_at = value[name]
        try:
            valid = value_at is None or (
                not isinstance(value_at, bool) and isinstance(value_at, (int, float))
                and math.isfinite(value_at)
            )
        except OverflowError:
            valid = False
        if not valid:
            raise ValueError("invalid population instant")
    if value["publication"] not in (None, "draft", "published"):
        raise ValueError("invalid population publication state")
    if len(json.dumps(value, allow_nan=False).encode()) > 65536:
        raise ValueError("population facts exceed byte capacity")


def coverage(value: Document, *, max_pages: int = 4) -> None:
    _fields(value, "outcome observed_at last_complete_at error pages")
    if value["outcome"] not in ("unknown", "complete", "partial", "unavailable"):
        raise ValueError("invalid population coverage")
    for name in ("observed_at", "last_complete_at"):
        if value[name] is not None:
            _integer(value[name])
    _integer(value["pages"])
    if value["pages"] > max_pages or not isinstance(value["error"], str) or len(value["error"]) > 128:
        raise ValueError("invalid population coverage bounds")


def _members(value: object) -> None:
    if not isinstance(value, list) or len(value) > MAX_PULLS * 2 or any(
        type(number) is not int or number < 1 for number in value
    ) or len(set(value)) != len(value):
        raise ValueError("invalid filtered membership")


def validate(value: object, namespace: str, *, version: int = 3) -> None:
    if version not in (3, 4):
        raise ValueError("filtered storage generation unsupported")
    native_groups = version == 4
    max_pages = 20 if native_groups else 4
    _fields(value, "repositories registrations events next_sequence")
    value = cast(Document, value)
    _integer(value["next_sequence"], 1)
    for name, maximum in (
        ("repositories", MAX_TARGETS), ("registrations", MAX_REGISTRATIONS), ("events", MAX_EVENTS),
    ):
        if not isinstance(value[name], list) or len(value[name]) > maximum:
            raise RepositoryBackpressure("filtered state capacity exceeded")
    identities: dict[str, RepositoryIdentity] = {}
    for repository in value["repositories"]:
        _fields(repository, "identity inventory pulls")
        identity = RepositoryIdentity.parse(repository["identity"])
        if identity.namespace != namespace or identity.key in identities:
            raise ValueError("filtered namespace/repository differs")
        identities[identity.key] = identity
        coverage(repository["inventory"], max_pages=max_pages)
        if not isinstance(repository["pulls"], list) or len(repository["pulls"]) > MAX_PULLS * 2:
            raise RepositoryBackpressure("filtered current-fact capacity exceeded")
        numbers: list[int] = []
        for pull in repository["pulls"]:
            _fields(pull, "number facts observed_at")
            _integer(pull["number"], 1)
            _integer(pull["observed_at"])
            facts(pull["facts"], identity, native_groups=native_groups)
            numbers.append(pull["number"])
        if len(set(numbers)) != len(numbers):
            raise ValueError("duplicate population identity")
    registrations: dict[str, Document] = {}
    requests: set[tuple[str, str]] = set()
    for row in value["registrations"]:
        _fields(row, "registration_id request_id consumer target expires_at acknowledged cancelled "
                "request delivered acknowledged_event members projected pending_removals coverage generation baseline "
                "projected_sequence")
        for name in ("registration_id", "request_id", "consumer", "target"):
            text(row[name])
        request_key = row["consumer"], row["request_id"]
        if row["target"] not in identities or row["registration_id"] in registrations or request_key in requests:
            raise ValueError("duplicate or unbound filtered registration")
        registrations[row["registration_id"]] = row
        requests.add(request_key)
        _fields(row["request"], "filter definition ttl")
        Expression.parse(row["request"]["filter"])
        if row["request"]["definition"] is not None:
            text(row["request"]["definition"])
        _integer(row["request"]["ttl"], 1)
        if row["request"]["ttl"] > 86400 or type(row["cancelled"]) is not bool:
            raise ValueError("invalid filtered lifetime")
        for name in ("expires_at", "acknowledged", "delivered"):
            _integer(row[name])
        if not row["acknowledged"] <= row["delivered"] < value["next_sequence"]:
            raise ValueError("invalid filtered delivery position")
        if row["acknowledged_event"] is not None:
            event_id(row["acknowledged_event"])
        _members(row["members"])
        _members(row["pending_removals"])
        if not set(row["pending_removals"]) <= set(row["members"]):
            raise ValueError("pending filtered removals differ from retained membership")
        if not isinstance(row["projected"], dict) or set(row["projected"]) != {
            str(number) for number in row["members"]
        }:
            raise ValueError("invalid filtered per-registration projection")
        for number, pull in row["projected"].items():
            _fields(pull, "number facts observed_at")
            if type(pull["number"]) is not int or str(pull["number"]) != number:
                raise ValueError("invalid projected population identity")
            _integer(pull["observed_at"])
            facts(pull["facts"], identities[row["target"]], native_groups=native_groups)
        coverage(row["coverage"], max_pages=max_pages)
        _integer(row["generation"], 1)
        _integer(row["projected_sequence"])
        if row["projected_sequence"] >= value["next_sequence"]:
            raise ValueError("invalid filtered projection order")
        if not isinstance(row["baseline"], dict) or len(json.dumps(row["baseline"]).encode()) > BASELINE_BYTES:
            raise ValueError("invalid filtered baseline")
    previous = 0
    for event in value["events"]:
        _fields(event, "sequence event_id target registration_id number kind facts")
        _integer(event["sequence"], 1)
        event_id(event["event_id"])
        row = registrations.get(event["registration_id"])
        if row is None or event["target"] != row["target"] or not (
            previous < event["sequence"] < value["next_sequence"]
        ):
            raise ValueError("invalid filtered event scope/order")
        previous = event["sequence"]
        if event["number"] is not None:
            _integer(event["number"], 1)
        if event["kind"] not in ("entry", "change", "departure", "coverage"):
            raise ValueError("invalid filtered event kind")
        if event["kind"] == "coverage":
            coverage(event["facts"], max_pages=max_pages)
        elif event["facts"] is not None:
            facts(event["facts"], identities[event["target"]], native_groups=native_groups)
    trim(value, new_sequence=value["next_sequence"], now=0, validate_only=True)


def protected(event: Document, registrations: list[Document], now: int) -> bool:
    row = next((r for r in registrations if r["registration_id"] == event["registration_id"]), None)
    return row is not None and row["acknowledged"] < event["sequence"] and (
        not row["cancelled"] and row["expires_at"] > now or event["sequence"] <= row["delivered"]
    )


def trim(value: Document, *, new_sequence: int, now: int, validate_only: bool = False) -> None:
    total = len(json.dumps(value, allow_nan=False).encode())
    payload = len(json.dumps({**value, "registrations": []}, allow_nan=False).encode())
    removed = 0
    events = value["events"]
    def fits() -> bool:
        return total <= MAX_CACHE_BYTES and payload <= MAX_CACHE_BYTES - METADATA_RESERVE_BYTES and (
            len(events) - removed <= MAX_EVENTS
        )
    if fits():
        return
    if validate_only:
        raise RepositoryBackpressure("filtered state byte capacity exceeded")
    retained: list[Document] = []
    for event in events:
        if not fits() and event["sequence"] < new_sequence and not protected(event, value["registrations"], now):
            amount = len(json.dumps(event, allow_nan=False).encode()) + (2 if len(events) - removed > 1 else 0)
            total, payload = total - amount, payload - amount
            removed += 1
        else:
            retained.append(event)
    if not fits():
        raise RepositoryBackpressure("unsettled filtered delivery retained")
    if removed:
        value["events"] = retained
