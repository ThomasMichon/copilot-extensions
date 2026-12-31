"""Privacy-safe categories for errors scoped to fixed-query member aliases."""

from __future__ import annotations

from typing import Any

_KINDS = {
    "FORBIDDEN": "forbidden",
    "NOT_FOUND": "not-found",
    "INTERNAL": "internal",
    "SERVICE_UNAVAILABLE": "service-unavailable",
    "UNPROCESSABLE": "unprocessable",
    "MAX_NODE_LIMIT_EXCEEDED": "node-limit",
}
_CANDIDATE_FIELDS = {
    "number", "state", "merged", "mergeable", "headRefOid", "baseRefOid",
    "baseRefName", "updatedAt", "title", "isDraft", "author",
}


def _area(path: list[Any]) -> str:
    tail = path[2:]
    if not tail:
        return "candidate"
    first = tail[0]
    if isinstance(first, str):
        if first in ("labels", "reviews"):
            return first
        if first in _CANDIDATE_FIELDS:
            return "candidate"
    if (
        len(tail) >= 5 and tail[:2] == ["commits", "nodes"]
        and type(tail[2]) is int and tail[2] == 0
        and tail[3] == "commit" and tail[4] in ("checkSuites", "statusCheckRollup")
    ):
        return "checks"
    return "other"


def member_errors(value: object, count: int) -> dict[int, str]:
    """Reject unscoped failures; retain only fixed kind/area labels per alias."""
    if not isinstance(value, list):
        raise ValueError("invalid batch errors")
    aliases = {f"p{index}": index for index in range(count)}
    categories: dict[int, tuple[str, str]] = {}
    for error in value:
        path = error.get("path") if isinstance(error, dict) else None
        if (
            not isinstance(path, list) or len(path) < 2 or path[0] != "repository"
            or not isinstance(path[1], str) or path[1] not in aliases
        ):
            raise ValueError("unscoped batch error")
        raw_kind = error.get("type")
        kind = _KINDS.get(raw_kind, "other") if isinstance(raw_kind, str) else "other"
        area = _area(path)
        index = aliases[path[1]]
        if previous := categories.get(index):
            kind = kind if kind == previous[0] else "mixed"
            area = area if area == previous[1] else "mixed"
        categories[index] = kind, area
    return {
        index: f"provider-member-error:{kind}:{area}"
        for index, (kind, area) in categories.items()
    }
