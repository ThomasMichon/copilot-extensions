"""Fixed, repository-scoped GitHub inventory query and page evidence."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

from .github_batch_query import API_BASE, ENDPOINT
from .observation_inventory import MAX_BYTES, MAX_PAGES, PAGE_SIZE

PROFILE = "compact-v1"
PROTOCOL = "agent-worktrees.pr-inventory-query/v1"
_DOCUMENT = """
query PRInventory($owner: String!, $name: String!, $first: Int!, $after: String) {
  rateLimit { cost remaining resetAt }
  repository(owner: $owner, name: $name) {
    nameWithOwner
    pullRequests(first: $first, after: $after, states: OPEN,
                 orderBy: {field: CREATED_AT, direction: ASC}) {
      totalCount
      pageInfo { hasNextPage endCursor }
      nodes { number state }
    }
  }
}
"""


def validate_selection(repository: str, page_size: int, api_base: str = API_BASE) -> None:
    """Reject unsupported endpoints and cardinality before acquiring credentials."""
    if (
        api_base != API_BASE or not isinstance(repository, str)
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9_.-]{1,100}", repository) is None
        or repository.split("/")[1] in (".", "..")
        or type(page_size) is not int or not 1 <= page_size <= PAGE_SIZE
    ):
        raise ValueError("compact inventory requires one GitHub.com repository and 1..50 members per page")


def _cursor(value: object) -> str:
    if (
        not isinstance(value, str) or not 1 <= len(value) <= 1024
        or not value.isascii() or not value.isprintable()
    ):
        raise ValueError("invalid inventory query cursor")
    return value


def query(repository: str, page_size: int, after: str | None = None) -> dict[str, object]:
    """Only variables carry caller data; no arbitrary document or fragment input."""
    validate_selection(repository, page_size)
    if after is not None:
        _cursor(after)
    owner, name = repository.split("/")
    return {
        "query": _DOCUMENT,
        "variables": {"owner": owner, "name": name, "first": page_size, "after": after},
    }


@dataclass(frozen=True)
class Page:
    numbers: tuple[int, ...]
    total: int
    has_next: bool
    cursor: str | None

    @classmethod
    def decode(cls, value: object, repository: str, page_size: int) -> Page:
        """A page with any GraphQL error is not accepted membership evidence."""
        if not isinstance(value, dict) or value.get("errors", []) != []:
            raise ValueError("inventory query contains errors")
        data = value.get("data")
        selected = data.get("repository") if isinstance(data, dict) else None
        if (
            not isinstance(selected, dict) or not isinstance(selected.get("nameWithOwner"), str)
            or selected["nameWithOwner"].casefold() != repository.casefold()
        ):
            raise ValueError("missing or foreign inventory repository")
        connection = selected.get("pullRequests")
        if not isinstance(connection, dict):
            raise ValueError("missing inventory connection")
        total, nodes, page = connection.get("totalCount"), connection.get("nodes"), connection.get("pageInfo")
        if (
            type(total) is not int or not 0 <= total <= 2_147_483_647
            or not isinstance(nodes, list) or len(nodes) > page_size
            or not isinstance(page, dict) or type(page.get("hasNextPage")) is not bool
            or "endCursor" not in page
        ):
            raise ValueError("invalid inventory connection")
        numbers = []
        for node in nodes:
            if (
                not isinstance(node, dict) or type(node.get("number")) is not int
                or not 1 <= node["number"] <= 2_147_483_647 or node.get("state") != "OPEN"
            ):
                raise ValueError("invalid inventory member")
            numbers.append(node["number"])
        cursor = _cursor(page["endCursor"]) if nodes else None
        if not nodes and (page["hasNextPage"] or page["endCursor"] is not None):
            raise ValueError("invalid empty inventory page")
        return cls(tuple(numbers), total, page["hasNextPage"], cursor)


def contract() -> dict[str, Any]:
    """Advertise optional support on the executing inventory provider."""
    return {
        "protocol": PROTOCOL, "option": "--query-profile", "profiles": [PROFILE],
        "providers": ["github"], "api_bases": [API_BASE], "endpoint": ENDPOINT,
        "source_config_api_bases": ["https://github.com", API_BASE],
        "credential": "observe/per-request", "effects": "query-only",
        "maximum_page_size": PAGE_SIZE, "max_pages": MAX_PAGES, "max_pulls": 1000,
        "max_seconds": 60, "max_query_nodes": 64, "expected_query_cost": 1,
        "capture_bytes": MAX_BYTES, "requires": ["curl"],
        "requires_binary_qualification": True,
        "caller_backoff_persistence_required": True, "rest_default": "unchanged",
    }
