"""Bounded ADO population discovery through the native observation credential owner."""

from __future__ import annotations

import json
import re
import time as time
from datetime import datetime
from email.utils import parsedate_to_datetime
import math
from pathlib import Path
import tempfile
from typing import Any, cast
from urllib.parse import quote, urlencode, urlsplit

from pr_filters import PROTOCOL, Expression
from pr_filters.acquisition import PROTOCOL as ACQUISITION_PROTOCOL
from pr_filters.acquisition import PROTOCOL_V2 as ACQUISITION_PROTOCOL_V2
from pr_filters.acquisition import plan

from .base import ProviderError, run_cli
from .observation_credentials import CredentialSource, ObservationCredentials
from .observation_inventory import MAX_BYTES as MAX_BYTES
from .observation_inventory import MAX_PAGES, PAGE_SIZE

MAX_REQUESTS = 64
MAX_PULLS = 1000
MAX_IDENTITIES = 128
MAX_HEADER_BYTES = 32768
MAX_RETRY_AFTER_SECONDS = 86400
DEFAULT_RATE_LIMIT_SECONDS = 60
RESULT_VERSIONS = (1, 2, 3)
ACQUISITION: dict[str, Any] = {
    "protocol": ACQUISITION_PROTOCOL, "user_ids": "uuid-lowercase",
    "query_fields": {"from": "creatorId", "assigned": "reviewerId"},
    "max_query_branches": MAX_REQUESTS,
}
ACQUISITION_V2: dict[str, Any] = {
    "protocol": ACQUISITION_PROTOCOL_V2, "user_ids": "uuid-lowercase",
    "group_ids": "uuid-lowercase",
    "query_fields": {"from": "creatorId", "assigned": "reviewerId"},
    "query_group_fields": {"assigned": "reviewerId"},
    "max_query_branches": MAX_PAGES,
}
CAPABILITIES: dict[str, Any] = {
    "protocol": PROTOCOL,
    "fields": ["repo", "from", "assigned", "age", "tags", "publication"],
    "groups": [],
    "age_fields": ["created"],
    "acquisition": ACQUISITION,
}
CAPABILITIES_V3: dict[str, Any] = {
    "protocol": PROTOCOL,
    "fields": ["repo", "from", "assigned", "age", "tags", "publication"],
    "groups": ["assigned"],
    "age_fields": ["created"],
    "acquisition": ACQUISITION_V2,
}
_GUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class _Limit(Exception):
    pass


class _RateLimited(Exception):
    def __init__(self, retry_after: int) -> None:
        self.retry_after = retry_after
        super().__init__(f"population rate limited ({retry_after}s)")


class _ReadError(ProviderError):
    def __init__(self, message: str, *, retry_after: int | None = None) -> None:
        self.retry_after = retry_after
        super().__init__(message)


def contract() -> dict[str, Any]:
    return {
        "protocol": "agent-worktrees.pr-population/v1", "filter_protocol": PROTOCOL,
        "result_versions": list(RESULT_VERSIONS),
        "providers": {"azure-devops": {
            **CAPABILITIES, "assigned_semantics": "native reviewer user IDs",
            "identity_semantics": "canonical lowercase IdentityRef.id UUID",
            "tags_semantics": "native PR labels; separate bounded read",
        }},
        "providers_v3": {"azure-devops": {
            **CAPABILITIES_V3,
            "assigned_semantics": "native individual reviewer user IDs",
            "assigned_groups_semantics": "native-container-ids/v1",
            "identity_semantics": "canonical lowercase IdentityRef.id UUID",
            "tags_semantics": "native PR labels; separate bounded read",
        }},
        "unsupported_providers": ["github", "gitea"],
        "credential": "observe/per-request", "effects": "read-only",
        "max_pages": MAX_PAGES, "max_pulls": MAX_PULLS, "page_size": PAGE_SIZE,
        "max_requests": MAX_REQUESTS, "max_seconds": 60,
        "max_capture_bytes": MAX_BYTES + 8, "max_json_bytes": MAX_BYTES,
        "max_identities_per_pull": MAX_IDENTITIES, "max_tags_per_pull": MAX_IDENTITIES,
        "max_query_branches": MAX_REQUESTS,
        "query_rotation": "offset/v1",
    }


def validate(
    provider: str, repo: object, api_base: object, expression: Expression,
    max_pages: int, max_pulls: int, *, result_version: int = 1,
) -> list[tuple[str, str] | None]:
    if type(result_version) is not int or result_version not in RESULT_VERSIONS:
        raise ValueError("unsupported population result version")
    if provider != "azure-devops" or (
        not isinstance(repo, str) or repo.count("/") != 1 or len(repo) > 256
        or any(not part or part in (".", "..") for part in repo.split("/"))
        or any(ord(char) < 32 or ord(char) == 127 for char in repo)
        or type(max_pages) is not int or not 1 <= max_pages <= MAX_PAGES
        or type(max_pulls) is not int or not 1 <= max_pulls <= MAX_PULLS
    ):
        raise ValueError("unsupported bounded population scope")
    if not isinstance(api_base, str) or not 1 <= len(api_base) <= 2048:
        raise ValueError("population organization endpoint is invalid")
    endpoint = urlsplit(api_base)
    if (endpoint.scheme != "https" or not endpoint.hostname or endpoint.query or endpoint.fragment
            or endpoint.username is not None or endpoint.password is not None
            or any(ord(char) < 33 or ord(char) == 127 for char in api_base)):
        raise ValueError("population requires an explicit HTTPS organization endpoint")
    endpoint.port
    if any(part in (".", "..") for part in endpoint.path.split("/")) or "%" in endpoint.path:
        raise ValueError("population requires a literal organization endpoint")
    if result_version == 3:
        expression.require(CAPABILITIES_V3, {repo})
        return plan(expression, ACQUISITION_V2)
    expression.require(CAPABILITIES, {repo})

    return plan(expression, ACQUISITION)


def _parse_retry_after(headers: list[tuple[str, str]], *, now: float) -> int | None:
    best: int | None = None
    for name, raw_value in headers:
        if name.casefold() != "retry-after":
            continue
        text = raw_value.strip()
        if not text:
            continue
        seconds: int | None = None
        if text.isascii() and text.isdigit():
            stripped = text.lstrip("0")
            if stripped:
                seconds = (
                    MAX_RETRY_AFTER_SECONDS
                    if len(stripped) > 6
                    else min(MAX_RETRY_AFTER_SECONDS, int(stripped))
                )
        else:
            try:
                dt = parsedate_to_datetime(text)
                if dt.tzinfo is not None:
                    delta = math.ceil(dt.timestamp() - now)
                    if delta > 0:
                        seconds = min(MAX_RETRY_AFTER_SECONDS, delta)
            except (TypeError, ValueError, OverflowError, OSError):
                seconds = None
        if seconds is not None:
            best = seconds if best is None else max(best, seconds)
    return best


def _parse_http_headers(raw_headers: str, *, now: float) -> tuple[int, int | None]:
    if not isinstance(raw_headers, str) or len(raw_headers.encode("latin-1", errors="ignore")) > MAX_HEADER_BYTES:
        raise _ReadError("population header capture exceeded")
    current = raw_headers
    final_status: int | None = None
    final_headers: list[tuple[str, str]] = []
    while current.startswith("HTTP/"):
        block, separator, rest = current.partition("\r\n\r\n")
        if not separator:
            block, separator, rest = current.partition("\n\n")
        lines = block.splitlines()
        if not lines:
            raise _ReadError("invalid population response status")
        parts = lines[0].split(None, 2)
        if len(parts) < 2 or not parts[1].isascii() or not parts[1].isdigit():
            raise _ReadError("invalid population response status")
        status = int(parts[1])
        if not 100 <= status <= 599:
            raise _ReadError("invalid population response status")
        reason = parts[2].casefold() if len(parts) > 2 else ""
        if 100 <= status < 200 or (
            status == 200 and "connection established" in reason and rest.startswith("HTTP/")
        ):
            if not separator:
                raise _ReadError("incomplete intermediate HTTP header block")
            current = rest
            continue
        parsed_headers: list[tuple[str, str]] = []
        for header_line in lines[1:]:
            key, colon, value = header_line.partition(":")
            if colon:
                parsed_headers.append((key.strip(), value.strip()))
        final_status = status
        final_headers = parsed_headers
        break
    if final_status is None or not 200 <= final_status <= 599:
        raise _ReadError("invalid population HTTP framing")
    return final_status, _parse_retry_after(final_headers, now=now)


def _read_bounded_headers(header_path: Path, *, now: float) -> tuple[int, int | None]:
    if not header_path.is_file():
        return 0, None
    with header_path.open("rb") as stream:
        raw_bytes = stream.read(MAX_HEADER_BYTES + 1)
    if not raw_bytes or len(raw_bytes) > MAX_HEADER_BYTES:
        return 0, None
    try:
        return _parse_http_headers(raw_bytes.decode("latin-1"), now=now)
    except _ReadError:
        return 0, None


def _read(url: str, credentials: ObservationCredentials, deadline: float) -> tuple[object, int | None]:
    if time.monotonic() >= deadline:
        raise _ReadError("population deadline exhausted")
    authorization = credentials.authorization()
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _ReadError("population deadline exhausted")
    with tempfile.TemporaryDirectory(prefix="pr-pop-hdr-") as tmp_dir:
        header_path = Path(tmp_dir) / "headers.txt"
        result = run_cli(
            ["curl", "-q", "--globoff", "--silent", "--show-error", "--dump-header", str(header_path),
             "--suppress-connect-headers", "--request", "GET",
             "--proto", "=https", "--max-redirs", "0", "--max-time", str(remaining),
             "--url", url, "--header", "@-", "--header", "Accept: application/json"],
            input_text="Authorization: " + authorization + "\n", timeout=remaining,
            max_stdout_bytes=MAX_BYTES, max_stderr_bytes=8192,
        )
        status, retry_after = _read_bounded_headers(header_path, now=time.time())
    if status in (429, 503):
        raise _RateLimited(retry_after or DEFAULT_RATE_LIMIT_SECONDS)
    if result.returncode or time.monotonic() >= deadline:
        raise _ReadError("population read unavailable", retry_after=retry_after)
    if status != 200 or len(result.stdout.encode("utf-8")) > MAX_BYTES:
        raise _ReadError("population read unavailable", retry_after=retry_after)
    try:
        value: object = json.loads(result.stdout)
        return value, retry_after
    except (ValueError, RecursionError):
        raise _ReadError("population returned invalid bounded JSON", retry_after=retry_after) from None


def _instant(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return instant.timestamp() if instant.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def _identity(value: object) -> str | None:
    identity = value.get("id") if isinstance(value, dict) else None
    return identity.lower() if isinstance(identity, str) and _GUID.fullmatch(identity.lower()) else None


def _facts(row: dict[str, Any], repo: str, *, include_assigned_groups: bool = False) -> dict[str, Any]:
    author = _identity(row.get("createdBy"))
    if isinstance(row.get("createdBy"), dict) and row["createdBy"].get("isContainer", False) is not False:
        author = None
    reviewers = row.get("reviewers")
    assigned: list[str] | None = None
    assigned_groups: list[str] | None = None
    if include_assigned_groups:
        if isinstance(reviewers, list) and len(reviewers) <= MAX_IDENTITIES and all(
            isinstance(item, dict) and _identity(item) is not None
            and type(item.get("isContainer", False)) is bool
            for item in reviewers
        ):
            assigned = sorted({
                cast(str, _identity(item))
                for item in reviewers
                if item.get("isContainer", False) is False
            })
            assigned_groups = sorted({
                cast(str, _identity(item))
                for item in reviewers
                if item.get("isContainer", False) is True
            })
    elif isinstance(reviewers, list) and len(reviewers) <= MAX_IDENTITIES and all(
        isinstance(item, dict) and _identity(item) is not None
        and item.get("isContainer", False) is False for item in reviewers
    ):
        assigned = sorted({cast(str, _identity(item)) for item in reviewers})
    draft = row.get("isDraft")
    base: dict[str, Any] = {
        "repo": repo, "from": [author] if author is not None else None,
        "assigned": assigned, "created_at": _instant(row.get("creationDate")),
        "activity_at": None, "tags": None,
        "publication": ("draft" if draft else "published") if type(draft) is bool else None,
    }
    if include_assigned_groups:
        base["assigned_groups"] = assigned_groups
    return base


def _page(value: object, repo: str) -> list[dict[str, Any]]:
    if not isinstance(value, dict) or not isinstance(value.get("value"), list):
        raise ValueError("invalid population page")
    rows: list[dict[str, Any]] = value["value"]
    if type(value.get("count")) is not int or value["count"] != len(rows) or len(rows) > PAGE_SIZE:
        raise ValueError("incomplete population page")
    project, repository = repo.split("/")
    seen: set[int] = set()
    for row in rows:
        if not isinstance(row, dict) or (
            type(row.get("pullRequestId")) is not int or row["pullRequestId"] <= 0
            or row["pullRequestId"] in seen or row.get("status") != "active"
        ):
            raise ValueError("invalid population member")
        native_repo = row.get("repository")
        native_project = native_repo.get("project") if isinstance(native_repo, dict) else None
        if not isinstance(native_project, dict) or (
            repository.casefold() not in {
                value.casefold() for value in (
                    cast(dict[str, Any], native_repo).get("name"),
                    cast(dict[str, Any], native_repo).get("id"),
                )
                if isinstance(value, str)
            }
            or project.casefold() not in {
                value.casefold() for value in (native_project.get("name"), native_project.get("id"))
                if isinstance(value, str)
            }
        ):
            raise ValueError("population member outside repository scope")
        seen.add(row["pullRequestId"])
    return rows


def _labels(value: object) -> list[str] | None:
    if not isinstance(value, dict) or not isinstance(value.get("value"), list):
        return None
    rows: list[dict[str, Any]] = value["value"]
    if (type(value.get("count")) is not int or value["count"] != len(rows)
            or len(rows) > MAX_IDENTITIES
            or any(not isinstance(item, dict) or not isinstance(item.get("name"), str)
                   or not 1 <= len(item["name"]) <= 256
                   or any(ord(char) < 32 for char in item["name"]) for item in rows)):
        return None
    return sorted({item["name"] for item in rows})


def population(
    provider: str, repo: str, *, api_base: str, expression: Expression,
    credential_source: CredentialSource,
    max_pages: int = 4, max_pulls: int = 200, deadline: float | None = None,
    query_offset: int = 0, result_version: int = 1,
) -> dict[str, Any]:
    if type(result_version) is not int or result_version not in RESULT_VERSIONS:
        raise ValueError("unsupported population result version")
    native_groups = result_version == 3
    queries = validate(
        provider, repo, api_base, expression, max_pages, max_pulls,
        result_version=result_version,
    )
    if type(query_offset) is not int or not 0 <= query_offset < MAX_REQUESTS:
        raise ValueError("population query offset outside bounded rotation")
    start = query_offset % len(queries)
    queries = queries[start:] + queries[:start]
    deadline = time.monotonic() + 60 if deadline is None else min(deadline, time.monotonic() + 60)
    endpoint = api_base.rstrip("/")
    project, repository = repo.split("/")
    base = (endpoint + "/" + quote(project, safe="") + "/_apis/git/repositories/"
            + quote(repository, safe="") + "/pullRequests")
    credentials = ObservationCredentials(
        credential_source, provider=provider, api_base=endpoint, repository=repo,
        max_requests=MAX_REQUESTS,
    )
    needs_tags = "tags" in expression.fields
    retry_after_seconds: int | None = None

    def _note_retry(seconds: int | None) -> None:
        nonlocal retry_after_seconds
        if seconds is not None:
            retry_after_seconds = seconds if retry_after_seconds is None else max(retry_after_seconds, seconds)

    result: dict[str, Any] = {
        "schema": "agent-worktrees.pr-population", "version": result_version,
        "provider": provider, "api_base": endpoint, "repo": repo,
        "filter_revision": expression.revision, "outcome": "partial", "pages": 0,
        "max_pages": max_pages, "max_pulls": max_pulls, "error": "page_limit", "pulls": [],
    }
    known: dict[int, dict[str, Any]] = {}
    now = time.time()
    try:
        for query_index, query in enumerate(queries):
            seen: set[int] = set()
            page = 0
            while True:
                if result["pages"] >= max_pages:
                    raise _Limit("page_limit")
                parameters: dict[str, str | int] = {
                    "searchCriteria.status": "active", "$top": PAGE_SIZE,
                    "$skip": page * PAGE_SIZE, "api-version": "7.1",
                }
                if query is not None:
                    key, identity = query
                    parameters["searchCriteria." + key] = identity
                payload, retry_after = _read(base + "?" + urlencode(parameters), credentials, deadline)
                _note_retry(retry_after)
                rows = _page(payload, repo)
                if seen.intersection(row["pullRequestId"] for row in rows):
                    # Reconcile conflicting facts on repeated rows to None before failing the scan
                    # so partial results never publish a definite entry/departure from stale metadata.
                    for row in rows:
                        number = row["pullRequestId"]
                        if number in known:
                            facts = _facts(row, repo, include_assigned_groups=native_groups)
                            accepted = known[number]["facts"]
                            for key, value in facts.items():
                                if accepted[key] != value:
                                    accepted[key] = None
                    raise ValueError("population page repeated")
                result["pages"] += 1
                if not rows:
                    if retry_after is not None and (
                        query_index + 1 < len(queries) or (needs_tags and result["pulls"])
                    ):
                        raise _RateLimited(retry_after)
                    break
                for row in rows:
                    number = row["pullRequestId"]
                    seen.add(number)
                    facts = _facts(row, repo, include_assigned_groups=native_groups)
                    if number not in known:
                        member: dict[str, Any] = {
                            "number": number, "facts": facts,
                            "match": expression.evaluate(
                                facts, now=now, native_assigned_groups=native_groups,
                            ),
                        }
                        known[number] = member
                        result["pulls"].append(member)
                        if len(known) >= max_pulls:
                            raise _Limit("pull_limit")
                    else:
                        # Overlapping query pages can straddle metadata changes.
                        accepted = known[number]["facts"]
                        for key, value in facts.items():
                            if accepted[key] != value:
                                accepted[key] = None
                if retry_after is not None:
                    raise _RateLimited(retry_after)
                page += 1
        result.update(outcome="complete", error="")
    except _RateLimited as limited:
        _note_retry(limited.retry_after)
        result.update(
            outcome="partial" if result["pages"] else "unavailable",
            error="rate_limited",
        )
    except _Limit as error:
        result["error"] = str(error)
    except _ReadError as error:
        _note_retry(error.retry_after)
        result.update(outcome="partial" if result["pages"] else "unavailable",
                      error="read_unavailable")
    except (OSError, ValueError, ProviderError, UnicodeError):
        result.update(outcome="partial" if result["pages"] else "unavailable",
                      error="read_unavailable")
    # Labels are a separate native collection fetched only when demanded by the filter.
    label_members = (
        result["pulls"]
        if needs_tags and result["error"] not in ("read_unavailable", "rate_limited")
        and retry_after_seconds is None
        else []
    )
    for index, member in enumerate(label_members):
        try:
            label_payload, retry_after = _read(
                base + f"/{member['number']}/labels?api-version=7.1", credentials, deadline,
            )
            _note_retry(retry_after)
            labels = _labels(label_payload)
            if labels is None:
                raise ValueError("population labels incomplete")
            member["facts"]["tags"] = labels
            if retry_after is not None and index + 1 < len(label_members):
                result.update(outcome="partial", error="rate_limited")
                break
        except _RateLimited as limited:
            _note_retry(limited.retry_after)
            result.update(outcome="partial", error="rate_limited")
            break
        except _ReadError as error:
            _note_retry(error.retry_after)
            result.update(outcome="partial", error="metadata_unavailable")
            break
        except (OSError, ValueError, ProviderError, UnicodeError):
            result.update(outcome="partial", error="metadata_unavailable")
            break
    for member in result["pulls"]:
        member["match"] = expression.evaluate(
            member["facts"], now=now, native_assigned_groups=native_groups,
        )
    # Activity is deliberately unsupported; tags are omitted when undemanded by the filter.
    ignored_none = {"activity_at"} if needs_tags else {"activity_at", "tags"}
    if any(any(value is None for key, value in member["facts"].items()
               if key not in ignored_none) or member["match"] == "unknown"
           for member in result["pulls"]):
        result.update(outcome="partial", error=result["error"] or "metadata_incomplete")
    if result_version >= 2:
        result["retry_after_seconds"] = retry_after_seconds
    members, result["pulls"] = result["pulls"], []
    size = len(json.dumps(result, allow_nan=False).encode("utf-8")) + 64
    for member in members:
        size += len(json.dumps(member, allow_nan=False).encode("utf-8")) + 2
        if size > MAX_BYTES:
            result.update(outcome="partial", error="capture_limit")
            break
        result["pulls"].append(member)
    return result
