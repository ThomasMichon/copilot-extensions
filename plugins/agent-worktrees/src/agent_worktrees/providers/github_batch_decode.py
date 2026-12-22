"""Strict query evidence, with independent per-member collection progress."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import re
from typing import Any

from ..pr_checks import ChecksReport
from ..pr_review_policy import KNOWN_REVIEW_STATES, normalized_review_time
from ..pr_snapshot import PRSnapshot, Review
from .github_batch_errors import member_errors
from .github_batch_query import (
    COLLECTIONS, MAX_RECORDS, PAGE_SIZE, RUN_PAGE_SIZE, SUITE_PAGE_SIZE, PageRequest,
)
from .github_checks import checks_from_data

_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def timestamp(value: object) -> float:
    if not isinstance(value, str) or re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?Z", value,
    ) is None:
        raise ValueError("invalid batch timestamp")
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00").timestamp()
    except (ValueError, OverflowError):
        raise ValueError("invalid batch timestamp") from None


def _text(value: object, *, maximum: int = 1024, empty: bool = False) -> str:
    if (
        not isinstance(value, str) or len(value) > maximum or (not value and not empty)
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise ValueError("invalid batch text")
    return value


def _oid(value: object) -> str:
    if not isinstance(value, str) or _OID.fullmatch(value) is None:
        raise ValueError("invalid batch commit identity")
    return value


@dataclass(frozen=True)
class Quota:
    cost: int
    remaining: int
    reset_at: str

    @classmethod
    def decode(cls, value: object) -> Quota:
        if (
            not isinstance(value, dict) or type(value.get("cost")) is not int
            or value["cost"] != 1 or type(value.get("remaining")) is not int
            or not 0 <= value["remaining"] <= 1_000_000_000
        ):
            raise ValueError("missing or unexpected batch quota")
        timestamp(value.get("resetAt"))
        return cls(value["cost"], value["remaining"], value["resetAt"])


@dataclass
class Collection:
    total: int | None = None
    cursor: str | None | bool = None
    nodes: list[dict[str, Any]] = field(default_factory=list)
    ids: set[str] = field(default_factory=set)
    cursors: set[str] = field(default_factory=set)

    def append(self, value: object) -> None:
        if self.cursor is False:
            raise ValueError("unexpected completed batch collection")
        if not isinstance(value, dict):
            raise ValueError("missing batch collection")
        total, nodes, page = value.get("totalCount"), value.get("nodes"), value.get("pageInfo")
        if (
            type(total) is not int or not 0 <= total <= MAX_RECORDS
            or not isinstance(nodes, list) or len(nodes) > PAGE_SIZE
            or not isinstance(page, dict) or type(page.get("hasNextPage")) is not bool
            or self.total is not None and total != self.total
        ):
            raise ValueError("invalid or changing batch collection")
        for node in nodes:
            if not isinstance(node, dict):
                raise ValueError("redacted batch collection member")
            identity = _text(node.get("id"))
            if identity in self.ids:
                raise ValueError("duplicate batch collection member")
            self.ids.add(identity)
        count = len(self.nodes) + len(nodes)
        if count > total or page["hasNextPage"] != (count < total):
            raise ValueError("incomplete batch collection")
        cursor = page.get("endCursor")
        if cursor is not None:
            cursor = _text(cursor)
            if not cursor.isascii() or cursor in self.cursors:
                raise ValueError("repeated batch collection cursor")
            self.cursors.add(cursor)
        if page["hasNextPage"]:
            if cursor is None or not nodes:
                raise ValueError("repeated batch collection cursor")
            self.cursor = cursor
        else:
            self.cursor = False
        self.total = total
        self.nodes.extend(nodes)


def _candidate(value: dict[str, Any], number: int) -> dict[str, Any]:
    if (
        type(value.get("number")) is not int or value["number"] != number
        or value.get("state") not in ("OPEN", "CLOSED", "MERGED")
        or type(value.get("merged")) is not bool or type(value.get("isDraft")) is not bool
        or value["merged"] != (value["state"] == "MERGED")
        or value.get("mergeable") not in ("MERGEABLE", "CONFLICTING", "UNKNOWN")
        or not isinstance(value.get("author"), dict)
    ):
        raise ValueError("missing or foreign batch candidate")
    timestamp(value.get("updatedAt"))
    return {
        "state": value["state"], "merged": value["merged"],
        "head": _oid(value.get("headRefOid")), "base": _oid(value.get("baseRefOid")),
        "base_ref": _text(value.get("baseRefName")),
        "updated_at": value["updatedAt"],
        "title": _text(value.get("title"), maximum=65536, empty=True),
        "draft": value["isDraft"], "author": _text(value["author"].get("login")),
        "mergeable": value["mergeable"],
    }


def _reviews(nodes: list[dict[str, Any]]) -> tuple[Review, ...]:
    result = []
    seen: set[int] = set()
    for node in nodes:
        raw = node.get("fullDatabaseId")
        if type(raw) is int:
            identity = raw
        elif isinstance(raw, str) and re.fullmatch(r"[1-9][0-9]{0,18}", raw):
            identity = int(raw)
        else:
            raise ValueError("missing numeric batch review identity")
        state, author, commit = node.get("state"), node.get("author"), node.get("commit")
        submitted_at = node.get("submittedAt")
        if (
            not 1 <= identity <= 9_223_372_036_854_775_807 or identity in seen
            or state not in KNOWN_REVIEW_STATES or not isinstance(author, dict)
            or submitted_at is not None and not isinstance(submitted_at, str)
            or state != "PENDING" and (
                not isinstance(submitted_at, str) or normalized_review_time(submitted_at) is None
            )
            or commit is not None and not isinstance(commit, dict)
        ):
            raise ValueError("invalid batch review provenance")
        seen.add(identity)
        result.append(Review(
            id=identity, state=state, user=_text(author.get("login")),
            submitted_at=str(submitted_at or ""),
            commit_id=_oid(commit.get("oid")) if commit is not None else "",
            dismissed=state == "DISMISSED",
        ))
    return tuple(result)


def _connection(value: object, size: int) -> tuple[int, list[Any], bool, str | None]:
    if not isinstance(value, dict):
        raise ValueError("missing batch check collection")
    total, page = value.get("totalCount"), value.get("pageInfo")
    items = value.get("edges", value.get("nodes"))
    if (
        type(total) is not int or not 0 <= total <= MAX_RECORDS
        or not isinstance(items, list) or len(items) > size
        or not isinstance(page, dict) or type(page.get("hasNextPage")) is not bool
        or any(not isinstance(item, dict) for item in items)
    ):
        raise ValueError("invalid or changing batch collection")
    cursor = page.get("endCursor")
    return total, items, page["hasNextPage"], None if cursor is None else _text(cursor)


def _status(node: dict[str, Any]) -> dict[str, Any]:
    timestamp(node.get("createdAt"))
    return {
        "context": _text(node.get("context")), "state": str(node.get("state")).lower(),
        "description": node.get("description"), "target_url": node.get("targetUrl"),
        "created_at": node["createdAt"],
    }


def _advance(cursor: str | None, more: bool, seen: set[str]) -> str:
    if not more or cursor is None or cursor in seen:
        raise ValueError("repeated batch collection cursor")
    seen.add(cursor)
    return cursor


@dataclass
class _Continuation:
    before: str | None
    suite: str
    cursor: str
    total: int
    count: int


@dataclass
class CheckSuites:
    """Head-commit check suites with provider-latest runs, plus legacy statuses.

    Runs are not re-selected by App, name or time; the provider's ``LATEST``
    filter matches the scalar REST read. Overflowing suites resume one at a time.
    Statuses come from bounded rollup pages until ``statusContextCount`` is met.
    Suite, per-suite run and status cursors belong to independent connections.
    """

    total: int | None = None
    after: str | None | bool = None
    pending: list[_Continuation] = field(default_factory=list)
    runs: list[dict[str, Any]] = field(default_factory=list)
    suites: set[str] = field(default_factory=set)
    run_ids: set[str] = field(default_factory=set)
    edge_cursors: set[str] = field(default_factory=set)
    run_cursors: dict[str, set[str]] = field(default_factory=dict)
    status_after: str | None | bool = None
    status_shape: tuple[int, int] | None = None
    status_seen: int = 0
    statuses: list[dict[str, Any]] = field(default_factory=list)
    status_ids: set[str] = field(default_factory=set)
    status_cursors: set[str] = field(default_factory=set)

    @property
    def _reading_suites(self) -> bool:
        return bool(self.pending) or self.after is not False

    @property
    def cursor(self) -> str | None | bool:
        if not self._reading_suites and self.status_after is False:
            return False
        return "incomplete"

    def request(self) -> tuple[str | None | bool, str | None, str | None | bool]:
        if self.pending:
            return self.pending[0].before, self.pending[0].cursor, self.status_after
        return self.after, None, self.status_after

    def _runs(self, suite: str, value: object, expected: int | None, count: int) -> tuple[int, int, str | None]:
        total, nodes, more, cursor = _connection(value, RUN_PAGE_SIZE)
        if expected is not None and total != expected:
            raise ValueError("invalid or changing batch collection")
        count += len(nodes)
        if count > total or more != (count < total) or more and not nodes:
            raise ValueError("incomplete batch collection")
        for node in nodes:
            identity = _text(node.get("id"))
            if identity in self.run_ids:
                raise ValueError("duplicate batch collection member")
            _text(node.get("name"))
            self.run_ids.add(identity)
            self.runs.append(node)
        if len(self.runs) > MAX_RECORDS:
            raise ValueError("invalid or changing batch collection")
        if not more:
            return total, count, None
        return total, count, _advance(cursor, more, self.run_cursors.setdefault(suite, set()))

    def _status_page(self, value: object) -> None:
        if value is None:
            if self.status_shape is not None:
                raise ValueError("batch check rollup changed")
            self.status_after = False
            return
        contexts = value.get("contexts") if isinstance(value, dict) else None
        total, nodes, more, cursor = _connection(contexts, PAGE_SIZE)
        assert isinstance(contexts, dict)
        expected = contexts.get("statusContextCount")
        if type(expected) is not int or not 0 <= expected <= total or (
            self.status_shape is not None and self.status_shape != (total, expected)
        ):
            raise ValueError("invalid or changing batch collection")
        self.status_shape = total, expected
        self.status_seen += len(nodes)
        if self.status_seen > total or more != (self.status_seen < total):
            raise ValueError("incomplete batch collection")
        for node in nodes:
            kind = node.get("__typename")
            if kind == "CheckRun":
                continue
            if kind != "StatusContext" or _text(node.get("id")) in self.status_ids:
                raise ValueError("duplicate batch status context")
            self.status_ids.add(node["id"])
            self.statuses.append(_status(node))
        if len(self.statuses) == expected:
            self.status_after = False
        elif len(self.statuses) > expected or not more:
            raise ValueError("incomplete batch collection")
        else:
            self.status_after = _advance(cursor, more, self.status_cursors)

    def append(self, suites: object = ..., rollup: object = ...) -> None:
        if self.cursor is False:
            raise ValueError("unexpected completed batch collection")
        if (suites is not ...) != self._reading_suites or (rollup is not ...) != (self.status_after is not False):
            raise ValueError("unexpected batch check collection")
        if rollup is not ...:
            self._status_page(rollup)
        if suites is ...:
            return
        size = 1 if self.pending else SUITE_PAGE_SIZE
        total, edges, more, end = _connection(suites, size)
        if self.total is not None and total != self.total:
            raise ValueError("invalid or changing batch collection")
        self.total = total
        nodes = []
        for edge in edges:
            node = edge.get("node")
            if not isinstance(node, dict):
                raise ValueError("redacted batch collection member")
            nodes.append((_text(edge.get("cursor")), _text(node.get("id")), node.get("checkRuns")))
        if self.pending:
            pending = self.pending[0]
            if len(nodes) != 1 or nodes[0][1] != pending.suite:
                raise ValueError("batch check suite continuation changed")
            _, pending.count, cursor = self._runs(pending.suite, nodes[0][2], pending.total, pending.count)
            if cursor is None:
                self.pending.pop(0)
            else:
                pending.cursor = cursor
            return
        before = self.after if isinstance(self.after, str) else None
        count = len(self.suites) + len(nodes)
        if count > total or more != (count < total) or more and (not nodes or end != nodes[-1][0]):
            raise ValueError("incomplete batch collection")
        for edge_cursor, suite, runs in nodes:
            if suite in self.suites or edge_cursor in self.edge_cursors:
                raise ValueError("duplicate batch collection member")
            self.suites.add(suite)
            self.edge_cursors.add(edge_cursor)
            run_total, run_count, cursor = self._runs(suite, runs, None, 0)
            if cursor is not None:
                self.pending.append(_Continuation(before, suite, cursor, run_total, run_count))
            before = edge_cursor
        self.after = end if more else False


def _checks(statuses: list[dict[str, Any]], nodes: list[dict[str, Any]]) -> ChecksReport:
    statuses = sorted(statuses, key=lambda row: row["created_at"], reverse=True)
    runs = [{
        "name": node["name"], "status": str(node.get("status")).lower(),
        "conclusion": str(node.get("conclusion")).lower(),
        "details_url": node.get("detailsUrl"), "html_url": node.get("url"),
        "output": {"summary": node.get("summary"), "title": node.get("title")},
    } for node in nodes]
    latest: dict[str, dict[str, Any]] = {}
    for row in statuses:
        latest.setdefault(row["context"].casefold(), row)
    states = [row["state"] for row in latest.values()]
    state = (
        "failure" if any(item in ("failure", "error") for item in states)
        else "pending" if "pending" in states else "success"
    )
    return checks_from_data(
        {"state": state, "total_count": len(statuses), "statuses": statuses},
        runs, runs_complete=True,
    )


@dataclass
class Member:
    number: int
    candidate: dict[str, Any] | None = None
    collections: dict[str, Collection | CheckSuites] = field(default_factory=lambda: {
        name: CheckSuites() if name == "checks" else Collection() for name in COLLECTIONS
    })
    reason: str = ""

    @property
    def complete(self) -> bool:
        return not self.reason and all(item.cursor is False for item in self.collections.values())

    def request(self) -> PageRequest:
        checks, runs, status = self._suites.request()
        return PageRequest(
            self.number, labels=self.collections["labels"].cursor,
            reviews=self.collections["reviews"].cursor, checks=checks, runs=runs, status=status,
        )

    @property
    def _suites(self) -> CheckSuites:
        suites = self.collections["checks"]
        assert isinstance(suites, CheckSuites)
        return suites

    def _nodes(self, name: str) -> list[dict[str, Any]]:
        collection = self.collections[name]
        assert isinstance(collection, Collection)
        return collection.nodes

    def append(self, value: object) -> None:
        if not isinstance(value, dict):
            raise ValueError("missing batch candidate")
        candidate = _candidate(value, self.number)
        if self.candidate is not None:
            # A moved base resets the provider's lazily computed mergeability;
            # an unchanged head/base may resolve UNKNOWN between pages.
            known = {item for item in (candidate["mergeable"], self.candidate["mergeable"])
                     if item != "UNKNOWN"}
            if len(known) > 1 or {**candidate, "mergeable": ""} != {**self.candidate, "mergeable": ""}:
                raise ValueError("batch candidate changed")
            candidate["mergeable"] = known.pop() if known else "UNKNOWN"
        self.candidate = candidate
        commits = value.get("commits")
        nodes = commits.get("nodes") if isinstance(commits, dict) else None
        if not isinstance(nodes, list) or len(nodes) != 1 or not isinstance(nodes[0], dict):
            raise ValueError("missing batch head commit")
        commit = nodes[0].get("commit")
        if not isinstance(commit, dict) or commit.get("oid") != candidate["head"]:
            raise ValueError("batch head commit changed")
        for name in COLLECTIONS:
            collection = self.collections[name]
            if collection.cursor is False:
                continue
            if isinstance(collection, CheckSuites):
                collection.append(commit.get("checkSuites", ...), commit.get("statusCheckRollup", ...))
            else:
                collection.append(value.get(name))

    def snapshot(self) -> PRSnapshot:
        if not self.complete or self.candidate is None:
            raise ValueError("incomplete batch candidate")
        value = self.candidate
        checks = _checks(self._suites.statuses, self._suites.runs)
        if not checks.complete:
            raise ValueError("incomplete batch checks")
        return PRSnapshot(
            pr_state="open" if value["state"] == "OPEN" else "closed",
            merged=value["merged"], head_sha=value["head"], base_sha=value["base"],
            base_ref=value["base_ref"], updated_at=value["updated_at"], endpoint="github.com",
            title=value["title"], draft=value["draft"], author=value["author"],
            mergeable={"MERGEABLE": True, "CONFLICTING": False, "UNKNOWN": None}[value["mergeable"]],
            reviews=_reviews(self._nodes("reviews")), reviews_complete=True,
            labels=tuple(_text(node.get("name")) for node in self._nodes("labels")),
            checks_state=checks.state, checks_complete=checks.complete,
            check_failures=checks.failures, check_failures_omitted=checks.omitted,
            superseded_check_failures=checks.superseded_failures,
            superseded_check_failures_omitted=checks.superseded_failures_omitted,
        )


def response(value: object, repository: str, count: int) -> tuple[dict[str, Any], dict[int, str], Quota]:
    """Unscoped errors invalidate the envelope; scoped failures isolate one alias."""
    if not isinstance(value, dict) or not isinstance(value.get("data"), dict):
        raise ValueError("missing batch data")
    data = value["data"]
    quota = Quota.decode(data.get("rateLimit"))
    selected = data.get("repository")
    if (
        not isinstance(selected, dict) or selected.get("nameWithOwner", "").casefold() != repository.casefold()
        or set(selected) != {"nameWithOwner", *(f"p{index}" for index in range(count))}
    ):
        raise ValueError("missing or foreign batch repository")
    return selected, member_errors(value.get("errors", []), count), quota
