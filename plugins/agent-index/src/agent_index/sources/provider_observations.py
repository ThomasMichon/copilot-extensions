"""Bounded optional child-work observations, never acquisition authorities."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from agent_index.indexing.work_counts import WorkCounts

MAX_OBSERVATION_BYTES = 65536
MAX_COUNT = 2**53 - 1
# Freeze v1 independently of additive in-process counter changes.
HTTP_FIELDS = (
    "attempts",
    "responses",
    "retries",
    "response_bytes",
    "not_modified",
    "json_results",
)
ACQUISITION_FIELDS = ("identity_records", "item_body_records", "comment_body_records")
HTTP_PURPOSES = frozenset(
    {"unclassified", "metadata", "identity_page", "item_body", "comment_page"}
)


class UnsupportedObservation(ValueError):
    """The executing reply selected a different diagnostic version."""


@dataclass(frozen=True)
class WorkObservation:
    http: dict[str, int] | None
    http_by_purpose: dict[str, dict[str, int]]
    acquisition_by_source: dict[str, dict[str, int]]


def _counters(value: object, names: tuple[str, ...]) -> dict[str, int]:
    if not isinstance(value, dict) or set(value) != set(names):
        raise ValueError("Work observation has invalid counter fields")
    result: dict[str, int] = {}
    for name in names:
        count = value[name]
        if type(count) is not int or not 0 <= count <= MAX_COUNT:
            raise ValueError("Work observation counters must be bounded nonnegative integers")
        result[name] = count
    return result


def _source(value: object, family: str) -> str:
    if (
        not isinstance(value, str)
        or not (value == family or value.startswith(family + ":"))
        or "://" in value
        or any(char in value for char in ("@", "?", "#"))
        or any(not part or part != part.strip() for part in value.split(":"))
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise ValueError("Work observation source is outside the executing family")
    return value


def parse_work_observation(data: object, family: str) -> WorkObservation:
    """Validate the entire compact observation before any caller aggregation."""
    if (
        not isinstance(data, dict)
        or set(data)
        != {
            "version",
            "http",
            "http_by_purpose",
            "acquisition_by_source",
        }
        or type(data.get("version")) is not int
        or data["version"] < 1
    ):
        raise ValueError("Work observation requires a complete versioned object")
    if data["version"] != 1:
        raise UnsupportedObservation("Unsupported work-observation version")
    http = None if data["http"] is None else _counters(data["http"], HTTP_FIELDS)
    purposes = data["http_by_purpose"]
    acquisition = data["acquisition_by_source"]
    if not isinstance(purposes, dict) or any(key not in HTTP_PURPOSES for key in purposes):
        raise ValueError("Work observation requires closed HTTP purposes")
    if not isinstance(acquisition, dict):
        raise ValueError("Work observation requires parsed-record source counters")
    parsed_purposes = {name: _counters(value, HTTP_FIELDS) for name, value in purposes.items()}
    if http is None:
        if parsed_purposes:
            raise ValueError("Unobserved HTTP cannot have measured purposes")
    elif any(
        sum(count[name] for count in parsed_purposes.values()) != http[name]
        for name in HTTP_FIELDS
    ):
        raise ValueError("Work observation purpose totals must equal aggregate HTTP")
    parsed_acquisition = {
        _source(name, family): _counters(value, ACQUISITION_FIELDS)
        for name, value in acquisition.items()
    }
    try:
        encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except UnicodeError as exc:
        raise ValueError("Work observation must be valid UTF-8") from exc
    if len(encoded) > MAX_OBSERVATION_BYTES:
        raise ValueError("Work observation exceeds 65536 compact UTF-8 bytes")
    return WorkObservation(http, parsed_purposes, parsed_acquisition)


def snapshot_work_observation(counts: WorkCounts, family: str) -> dict[str, Any] | None:
    """Export existing direct observations; invalid diagnostics cannot fail acquisition."""
    try:
        data = {
            "version": 1,
            "http": {name: getattr(counts.http, name) for name in HTTP_FIELDS}
            if counts.http is not None
            else None,
            "http_by_purpose": {
                name: {field: getattr(value, field) for field in HTTP_FIELDS}
                for name, value in counts.http_by_purpose.items()
            },
            "acquisition_by_source": {
                name: {field: getattr(value, field) for field in ACQUISITION_FIELDS}
                for name, value in counts.acquisition_by_source.items()
            },
        }
        parse_work_observation(data, family)
    except (AttributeError, TypeError, ValueError):
        return None
    return data
