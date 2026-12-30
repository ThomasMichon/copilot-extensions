"""Bounded native ADO reads for the centralized PR driver, not a public HTTP tool."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from http.client import HTTPException, HTTPResponse, HTTPSConnection
from io import BufferedReader, RawIOBase
from typing import Any, cast
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from .base import ProviderError
from .dual_stack import connect_dual_stack
from .observation_credentials import (
    CredentialSource,
    ObservationCredentialError,
    ObservationCredentials,
)


MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_RECORDS = 20_000


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(
        self, req: Any, fp: Any, code: Any, msg: Any, headers: Any, newurl: Any,
    ) -> None:
        return None


class _ReadDeadlineExpired(TimeoutError):
    pass


class _DeadlineRaw(RawIOBase):
    def __init__(self, raw: Any, sock: Any, deadline: float, clock: Callable[[], float]) -> None:
        self.raw, self.sock = raw, sock
        self.deadline, self.clock = deadline, clock

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        remaining = self.deadline - self.clock()
        if remaining <= 0:
            raise _ReadDeadlineExpired("ADO observation read budget exhausted")
        self.sock.settimeout(min(20, remaining))
        try:
            return cast(int, self.raw.readinto(buffer))
        except TimeoutError as exc:
            if remaining <= 20:
                raise _ReadDeadlineExpired("ADO observation read budget exhausted") from exc
            raise

    def close(self) -> None:
        try:
            self.raw.close()
        finally:
            super().close()


class _DeadlineSocket:
    def __init__(self, sock: Any, deadline: float, clock: Callable[[], float]) -> None:
        self.sock, self.deadline, self.clock = sock, deadline, clock

    def __getattr__(self, name: str) -> Any:
        return getattr(self.sock, name)

    def makefile(self, mode: str) -> BufferedReader:
        raw = self.sock.makefile(mode, buffering=0)
        return BufferedReader(_DeadlineRaw(raw, self.sock, self.deadline, self.clock))


class _DeadlineHTTPSConnection(HTTPSConnection):
    def __init__(
        self, host: str, *, deadline: float, clock: Callable[[], float], **kwargs: Any,
    ) -> None:
        super().__init__(host, **kwargs)

        def dial(
            address: tuple[str, int],
            timeout: Any = None,
            source_address: tuple[str, int] | None = None,
        ) -> Any:
            remaining = deadline - clock()
            if remaining <= 0:
                raise _ReadDeadlineExpired("ADO observation read budget exhausted")
            effective = (
                min(float(timeout), remaining)
                if isinstance(timeout, (int, float))
                else remaining
            )
            return connect_dual_stack(
                address, timeout=effective, source_address=source_address, clock=clock,
            )

        self._create_connection = dial

        def response(sock: Any, *args: Any, **options: Any) -> HTTPResponse:
            # Wrap below HTTP buffering, including chunk framing and proxy headers.
            return HTTPResponse(
                cast(Any, _DeadlineSocket(sock, deadline, clock)), *args, **options,
            )

        self.response_class = cast(type[HTTPResponse], response)


class _DeadlineHTTPSHandler(HTTPSHandler):
    def __init__(self, deadline: float, clock: Callable[[], float]) -> None:
        super().__init__()
        self.deadline, self.clock = deadline, clock

    def https_open(self, req: Request) -> Any:
        def connection(host: str, **kwargs: Any) -> _DeadlineHTTPSConnection:
            return _DeadlineHTTPSConnection(
                host, deadline=self.deadline, clock=self.clock, **kwargs,
            )

        return self.do_open(connection, req, context=getattr(self, "_context", None))


@dataclass(frozen=True)
class Collection:
    records: tuple[dict[str, Any], ...] = ()
    error: str = ""
    count_verified: bool = False

    @property
    def complete(self) -> bool:
        return not self.error


@dataclass(frozen=True)
class BuildTimelineResult:
    failed_tasks: tuple[dict[str, Any], ...] = ()
    available: bool = True
    endpoint: str = ""
    status: str = "available"


def _header_values(headers: Any, name: str) -> list[Any]:
    get_all = getattr(headers, "get_all", None)
    if callable(get_all):
        return list(get_all(name) or ())
    value = headers.get(name)
    return [value] if value is not None else []


def _validate_no_content_response(response: Any) -> None:
    """Validate that an HTTP 204 response carries no framing headers or exposed body.

    ``http.client.HTTPResponse`` stops before reading unframed extra bytes on
    204, so validating response headers (``Content-Length``,
    ``Transfer-Encoding``, ``x-ms-continuationtoken``) alongside any bytes
    exposed by the response object is the strongest check available.
    """
    headers = response.headers
    if any(
        not isinstance(value, str) or bool(value.strip())
        for value in _header_values(headers, "x-ms-continuationtoken")
    ):
        raise ProviderError("ADO observation returned unexpected continuation for HTTP 204")
    if _header_values(headers, "Transfer-Encoding"):
        raise ProviderError("ADO observation returned unexpected content for HTTP 204")
    for raw_length in _header_values(headers, "Content-Length"):
        if not isinstance(raw_length, str):
            raise ProviderError("ADO observation returned unexpected content for HTTP 204")
        stripped = raw_length.strip()
        if not stripped or not all(ch == "0" for ch in stripped):
            raise ProviderError("ADO observation returned unexpected content for HTTP 204")
    if response.read(1):
        raise ProviderError("ADO observation returned unexpected content for HTTP 204")


class AdoReader:
    def __init__(
        self,
        provider: Any,
        repo: str,
        number: int,
        api_base: str,
        token: str | None,
        *,
        opener: Any = None,
        clock: Callable[[], float] = time.monotonic,
        budget: float = 120,
        credential_source: CredentialSource | None = None,
    ) -> None:
        try:
            parsed = urlsplit(api_base)
            invalid = (
                parsed.scheme != "https" or not parsed.hostname or parsed.query or parsed.fragment
                or parsed.username is not None or parsed.password is not None
            )
            _ = parsed.port
        except ValueError:
            invalid = True
        if invalid:
            raise ProviderError("ADO observation requires a configured HTTPS organization endpoint")
        project, repository = provider._split_repo(repo)
        self.api_base = api_base.rstrip("/")
        self.base = (api_base.rstrip("/") + "/" + quote(project, safe="")
                     + "/_apis/git/repositories/" + quote(repository, safe="")
                     + f"/pullRequests/{number}")
        self.project_base = self.base.split("/_apis/git/", 1)[0] + "/_apis"
        if credential_source is not None and token is not None:
            raise ProviderError("Explicit tokens and renewable observation credentials are exclusive")
        self.credentials = (
            ObservationCredentials(credential_source, provider="azure-devops",
                                   api_base=api_base.rstrip("/"), repository=repo)
            if credential_source is not None else None
        )
        self._authorization = ""
        if self.credentials is None:
            header, error = provider._auth_header(token)
            if error:
                raise ProviderError("ADO observation authentication is unavailable")
            name, separator, value = header.partition(":")
            if not separator or name.casefold() != "authorization" or not value.strip():
                raise ProviderError("ADO observation received an invalid authentication binding")
            self._authorization = value.strip()
        self.clock = clock
        self.deadline = clock() + budget
        self.opener = opener or build_opener(NoRedirect(), _DeadlineHTTPSHandler(self.deadline, clock))

    def _json(
        self, url: str, *, query: dict[str, Any] | None = None, allow_no_content: bool = False,
    ) -> tuple[dict[str, Any] | None, str]:
        remaining = self.deadline - self.clock()
        if remaining <= 0:
            raise ProviderError("ADO observation read budget exhausted", transient=True)
        if query:
            url += ("&" if "?" in url else "?") + urlencode(query)
        authorization = self._authorization
        if self.credentials is not None:
            if not url.startswith(self.credentials.api_base + "/"):
                raise ObservationCredentialError("ADO observation credential target mismatch")
            authorization = self.credentials.authorization()
            remaining = self.deadline - self.clock()
            if remaining <= 0:
                raise ProviderError("ADO observation read budget exhausted", transient=True)
        request = Request(url, headers={"Authorization": authorization, "Accept": "application/json"})
        try:
            with self.opener.open(request, timeout=min(20, remaining)) as response:
                if allow_no_content and response.status == 204:
                    _validate_no_content_response(response)
                    return None, ""
                if response.status != 200:
                    raise ProviderError(f"ADO observation GET returned HTTP {response.status}")
                data = response.read(MAX_RESPONSE_BYTES + 1)
                continuation = response.headers.get("x-ms-continuationtoken", "")
        except HTTPError as exc:
            if self.credentials is not None and exc.code in (401, 403):
                raise ObservationCredentialError(
                    "ADO observation authorization lost", transient=True,
                ) from None
            raise ProviderError(f"ADO observation GET returned HTTP {exc.code}",
                                transient=exc.code in (408, 429) or exc.code >= 500) from None
        except (HTTPException, URLError, OSError, TimeoutError) as exc:
            if (isinstance(exc, _ReadDeadlineExpired)
                    or isinstance(getattr(exc, "reason", None), _ReadDeadlineExpired)
                    or self.clock() >= self.deadline):
                raise ProviderError("ADO observation read budget exhausted", transient=True) from exc
            raise ProviderError("ADO observation transport unavailable", transient=True) from exc
        if len(data) > MAX_RESPONSE_BYTES:
            raise ProviderError("ADO observation response exceeds its byte limit")
        try:
            result = json.loads(data)
        except (ValueError, UnicodeError) as exc:
            raise ProviderError("ADO observation returned invalid JSON") from exc
        if not isinstance(result, dict):
            raise ProviderError("ADO observation returned an unexpected JSON shape")
        return result, continuation

    def json(
        self, url: str, *, query: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], str]:
        result, continuation = self._json(url, query=query, allow_no_content=False)
        if result is None:
            raise ProviderError("ADO observation GET returned HTTP 204")
        return result, continuation

    def collection(
        self,
        url: str,
        *,
        skip_paging: bool = False,
        continuation_paging: bool = False,
        require_count: bool = False,
    ) -> Collection:
        records: list[dict[str, Any]] = []
        seen_pages: set[str] = set()
        seen_tokens: set[str] = set()
        token = ""
        count_verified = True
        try:
            for page in range(201):
                query: dict[str, Any] | None = (
                    {"$top": 100, "$skip": page * 100} if skip_paging else None
                )
                if continuation_paging:
                    query = {"$top": 100, **({"continuationToken": token} if token else {})}
                body, continuation = self.json(url, query=query)
                values = body.get("value")
                if not isinstance(values, list) or any(not isinstance(item, dict) for item in values):
                    raise ProviderError("ADO observation collection has an invalid shape")
                if continuation and not continuation_paging:
                    raise ProviderError("ADO observation collection supplied an unsupported continuation")
                count = body.get("count")
                count_verified = count_verified and type(count) is int
                if require_count and type(count) is not int:
                    raise ProviderError("ADO observation collection lacks native count evidence")
                if count is not None and (type(count) is not int or count != len(values)):
                    raise ProviderError("ADO observation collection count is inconsistent")
                signature = json.dumps(values, sort_keys=True)
                if values and signature in seen_pages:
                    raise ProviderError("ADO observation pagination repeated a page")
                seen_pages.add(signature)
                records.extend(values)
                if len(records) > MAX_RECORDS:
                    raise ProviderError("ADO observation collection exceeds its record limit")
                if continuation_paging and continuation:
                    if not isinstance(continuation, str) or continuation in seen_tokens:
                        raise ProviderError("ADO observation continuation repeated or is invalid")
                    seen_tokens.add(continuation)
                    token = continuation
                    continue
                if continuation_paging or not skip_paging or len(values) < 100:
                    return Collection(tuple(records), count_verified=count_verified)
            raise ProviderError("ADO observation pagination limit reached")
        except ObservationCredentialError:
            raise
        except ProviderError as exc:
            return Collection(tuple(records), str(exc))

    def pr(self) -> dict[str, Any]:
        body, continuation = self.json(self.base + "?api-version=7.1")
        if continuation:
            raise ProviderError("ADO PR metadata unexpectedly requires continuation")
        return body

    def identity(self) -> dict[str, Any]:
        body, continuation = self.json(
            self.api_base + "/_apis/connectionData?api-version=7.1-preview.1",
        )
        if continuation:
            raise ProviderError("ADO identity unexpectedly requires continuation")
        return body

    def iteration_changes(self, iteration: int) -> Collection:
        if type(iteration) is not int or iteration <= 0:
            raise ProviderError("ADO changes require a positive iteration")
        records, seen = [], set()
        skip, top = 0, 100
        try:
            for _ in range(201):
                body, continuation = self.json(
                    self.base + f"/iterations/{iteration}/changes?api-version=7.1",
                    query={"$compareTo": 0, "$top": top, "$skip": skip},
                )
                values = body.get("changeEntries")
                if (
                    continuation or not isinstance(values, list)
                    or any(not isinstance(row, dict) for row in values)
                ):
                    raise ProviderError("ADO iteration changes have an invalid page")
                signature = json.dumps(values, sort_keys=True)
                if values and signature in seen:
                    raise ProviderError("ADO iteration changes repeated a page")
                if values:
                    seen.add(signature)
                records.extend(values)
                if len(records) > MAX_RECORDS:
                    raise ProviderError("ADO iteration changes exceed the record limit")
                if "nextSkip" not in body and "nextTop" not in body:
                    if not values:
                        return Collection(tuple(records))
                    # Cursorless native responses need a real empty-page
                    # witness; a short nonempty page is not terminal evidence.
                    skip += len(values)
                    continue
                next_skip, next_top = body.get("nextSkip"), body.get("nextTop")
                if (
                    type(next_skip) is not int or type(next_top) is not int
                    or next_skip < 0 or next_top < 0
                ):
                    raise ProviderError("ADO iteration changes lack continuation evidence")
                if next_top == 0:
                    return Collection(tuple(records))
                if next_top > MAX_RECORDS:
                    raise ProviderError("ADO iteration change continuation exceeds the record budget")
                if not values or next_skip <= skip:
                    raise ProviderError("ADO iteration changes repeated or failed to advance")
                skip, top = next_skip, next_top
            raise ProviderError("ADO iteration changes exceed the page limit")
        except ObservationCredentialError:
            raise
        except ProviderError as exc:
            return Collection(tuple(records[:MAX_RECORDS]), str(exc))

    def iterations(self, *, require_count: bool = False) -> Collection:
        return self.collection(self.base + "/iterations?api-version=7.1", require_count=require_count)

    def threads(self, *, require_count: bool = False) -> Collection:
        return self.collection(self.base + "/threads?api-version=7.1", require_count=require_count)

    def statuses(self) -> Collection:
        return self.collection(self.base + "/statuses?api-version=7.1")

    def evaluations(self, project_id: str, number: int) -> Collection:
        artifact = f"vstfs:///CodeReview/CodeReviewId/{project_id}/{number}"
        url = self.project_base + "/policy/evaluations?" + urlencode({
            "artifactId": artifact, "includeNotApplicable": "true", "api-version": "7.1-preview.1",
        })
        return self.collection(url, skip_paging=True)

    def configurations(self, repository_id: str, ref_name: str) -> Collection:
        if not repository_id or not ref_name:
            return Collection(error="Target branch policy scope is unavailable")
        url = self.project_base + "/git/policy/configurations?" + urlencode({
            "repositoryId": repository_id, "refName": ref_name, "api-version": "7.1",
        })
        return self.collection(url, continuation_paging=True)

    def build(self, number: int) -> dict[str, Any]:
        body, continuation = self.json(self.project_base + f"/build/builds/{number}?api-version=7.1")
        if continuation:
            raise ProviderError("ADO build metadata unexpectedly requires continuation")
        return body

    def timeline_diagnostics(self, number: int) -> BuildTimelineResult:
        endpoint = f"build/builds/{number}/timeline"
        body, continuation = self._json(
            self.project_base + f"/{endpoint}?api-version=7.1",
            allow_no_content=True,
        )
        if body is None:
            return BuildTimelineResult(
                failed_tasks=(), available=False, endpoint=endpoint, status="no_content",
            )
        records = body.get("records")
        if continuation or not isinstance(records, list) or any(
            not isinstance(record, dict) for record in records
        ):
            raise ProviderError("ADO build timeline evidence is incomplete")
        failed: list[dict[str, Any]] = []
        for record in records:
            if record.get("type") != "Task" or record.get("result") != "failed":
                continue
            log_obj = record.get("log")
            if log_obj is not None and not isinstance(log_obj, dict):
                raise ProviderError("ADO build timeline evidence is incomplete")
            issues = record.get("issues")
            if issues is not None and (
                not isinstance(issues, list) or any(not isinstance(issue, dict) for issue in issues)
            ):
                raise ProviderError("ADO build timeline evidence is incomplete")
            if len(failed) < 5:
                failed.append({
                    "task": str(record.get("name") or ""),
                    "log": str((log_obj or {}).get("url") or ""),
                    "errors": [
                        str(issue.get("message", ""))[:300]
                        for issue in (issues or ())
                        if issue.get("type") == "error"
                    ][:3],
                })
        return BuildTimelineResult(
            failed_tasks=tuple(failed), available=True, endpoint=endpoint, status="available",
        )

    def failed_tasks(self, number: int) -> tuple[dict[str, Any], ...]:
        return self.timeline_diagnostics(number).failed_tasks
