"""Complete, read-only repository inventories through the selected provider."""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, Protocol
from urllib.parse import quote, urlsplit

from .base import ProviderError, run_cli
from .gitea_pagination import CountedResponse
from .observation_credentials import github_endpoint


class GitHubInventoryOwner(Protocol):
    def authority_endpoint(self, api_base: str = "") -> str: ...

    def _env(self, token: str | None, *, host: str = "") -> dict[str, str]: ...


class GiteaInventoryOwner(Protocol):
    def authority_endpoint(self, api_base: str = "") -> str: ...

    def _api(self, api_base: str, path: str) -> str: ...

    def _curl_with_retry(
        self, method: str, url: str, token: Any, *, payload: dict[str, Any] | None = None,
    ) -> tuple[int, str]: ...


def github_open_pulls(
    owner: GitHubInventoryOwner, repo: str, *, api_base: str = "",
    token: str | None = None, expected_login: str | None = None,
) -> tuple[dict[str, Any], ...]:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) or any(
        part in (".", "..") for part in repo.split("/")
    ):
        raise ProviderError("Open-PR inventory requires an exact owner/repository")
    authority = owner.authority_endpoint(api_base)
    host, endpoint = github_endpoint(authority)
    expected_address = urlsplit("https://" + authority)
    env = owner._env(token, host=host)
    if token:
        env.update({name: token for name in (
            "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
        )})
    if expected_login:
        identity = run_cli(["gh", "api", "--hostname", host, endpoint + "/user", "--jq", ".login"], env=env)
        if identity.returncode or identity.stdout.strip().casefold() != expected_login.casefold():
            raise ProviderError("Repository-scoped GitHub identity could not be verified")
    records: dict[int, dict[str, Any]] = {}
    projection = (
        "[.[] | {number,url:.html_url,state,title,created_at,"
        "author:.user.login,head_sha:.head.sha,head_ref:.head.ref,"
        "base_ref:.base.ref,base_sha:.base.sha,body:.body,base_repo:.base.repo.full_name}]"
    )
    response = run_cli([
        "gh", "api", "--hostname", host,
        f"{endpoint}/repos/{quote(repo, safe='/')}/pulls?state=open&per_page=100",
        "--paginate", "--jq", projection,
    ], env=env)
    if response.returncode:
        raise ProviderError(f"Open-PR inventory did not complete: {response.stderr.strip()}")
    decoder = json.JSONDecoder()
    remaining = response.stdout.lstrip("\ufeff").strip()
    if not remaining:
        raise ProviderError("Open-PR inventory returned no page")
    for page in range(1, 10001):
        try:
            rows, end = decoder.raw_decode(remaining)
        except (ValueError, TypeError) as error:
            raise ProviderError(f"Open-PR inventory page {page} is not JSON") from error
        if not isinstance(rows, list) or len(rows) > 100:
            raise ProviderError(f"Open-PR inventory page {page} is not a bounded array")
        for row in rows:
            if not isinstance(row, dict):
                raise ProviderError(f"Open-PR inventory page {page} contains a non-object")
            number = row.get("number")
            required = ("url", "created_at", "base_repo")
            optional = ("title", "author", "head_sha")
            if (
                type(number) is not int or number <= 0
                or row.get("state") != "open"
                or any(not isinstance(row.get(key), str) or not row[key] for key in required)
                or any(key not in row or row[key] is not None and (
                    not isinstance(row[key], str) or not row[key]
                ) for key in optional)
                or row["base_repo"].lower() != repo.lower()
            ):
                raise ProviderError(f"Open-PR inventory page {page} contains invalid PR data")
            try:
                created = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
                address = urlsplit(row["url"])
                same_authority = (
                    address.hostname == expected_address.hostname
                    and (address.port or 443) == (expected_address.port or 443)
                )
            except ValueError as error:
                raise ProviderError("Open-PR inventory has an invalid address or creation timestamp") from error
            if (
                created.tzinfo is None or address.scheme != "https"
                or not same_authority
                or address.username is not None or address.password is not None
                or address.query or address.fragment
                or address.path.rstrip("/").lower() != f"/{repo}/pull/{number}".lower()
            ):
                raise ProviderError("Open-PR inventory has an invalid PR address or timestamp")
            record = {
                key: value for key, value in row.items()
                if key not in ("state", "base_repo", "body")
            }
            if "head_ref" in record and record["head_ref"] is not None and not isinstance(record["head_ref"], str):
                raise ProviderError(f"Open-PR inventory page {page} contains invalid head_ref")
            if "base_ref" in record and record["base_ref"] is not None and not isinstance(record["base_ref"], str):
                raise ProviderError(f"Open-PR inventory page {page} contains invalid base_ref")
            if "base_sha" in record and record["base_sha"] is not None and not isinstance(record["base_sha"], str):
                raise ProviderError(f"Open-PR inventory page {page} contains invalid base_sha")
            raw_body = row.get("body")
            if raw_body is not None and not isinstance(raw_body, str):
                raise ProviderError(f"Open-PR inventory page {page} contains invalid PR body")
            if isinstance(raw_body, str) and raw_body:
                from ..pr_sweep_signals import parse_source_attribution

                parsed_attr = parse_source_attribution(raw_body)
                if parsed_attr is not None:
                    record["source_attribution"] = parsed_attr
            record["metadata_unknown"] = [key for key in optional if row[key] is None]
            if number in records:
                raise ProviderError("Open-PR pagination repeated a PR; inventory is incomplete")
            records[number] = record
        remaining = remaining[end:].strip()
        if not remaining:
            return tuple(records.values())
    raise ProviderError("Open-PR inventory exceeded its page bound; inventory is incomplete")


def _gitea_optional_text(value: object, *, allow_empty: bool = False) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or (not allow_empty and not value):
        raise ProviderError("Open-PR inventory contains invalid PR metadata")
    return value


def gitea_open_pulls(
    owner: GiteaInventoryOwner, repo: str, *, api_base: str = "",
    token: str | None = None,
) -> tuple[dict[str, Any], ...]:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) or any(
        part in (".", "..") for part in repo.split("/")
    ):
        raise ProviderError("Open-PR inventory requires an exact owner/repository")
    if not token:
        raise ProviderError("Gitea provider needs a token to list PRs.")
    authority = owner.authority_endpoint(api_base)
    if not authority:
        raise ProviderError(
            "Gitea provider needs 'pr.api_base' (e.g. "
            "https://host/gitea) to know which instance to call."
        )
    try:
        expected_address = urlsplit(authority)
        expected_port = expected_address.port
    except ValueError as error:
        raise ProviderError("Open-PR inventory requires a valid Gitea api_base") from error
    if (
        expected_address.scheme not in ("http", "https")
        or not expected_address.hostname
        or expected_address.username is not None
        or expected_address.password is not None
        or expected_address.query
        or expected_address.fragment
    ):
        raise ProviderError("Open-PR inventory requires a valid Gitea api_base")
    expected_scheme = expected_address.scheme.lower()
    expected_host = expected_address.hostname.lower()
    expected_effective_port = expected_port or (443 if expected_scheme == "https" else 80)
    expected_prefix = expected_address.path.rstrip("/")

    records: dict[int, dict[str, Any]] = {}
    page_size = 50
    total: int | None = None
    for page in range(1, 10001):
        url = owner._api(
            api_base,
            f"/repos/{quote(repo, safe='/')}/pulls?state=open&limit={page_size}&page={page}",
        )
        response = owner._curl_with_retry("GET", url, token)
        status, body = response
        if status != 200:
            raise ProviderError(
                f"Gitea open-PR inventory failed (HTTP {status}) on page {page} for {repo}",
                transient=status in (0, 408, 429) or status >= 500,
            )
        count = response.total_count if isinstance(response, CountedResponse) else None
        if page == 1:
            total = count
        elif total is not None and count != total:
            raise ProviderError(
                "Gitea open-PR count changed or became unavailable", transient=True,
            )
        try:
            rows = json.loads(body)
        except (ValueError, TypeError) as error:
            raise ProviderError(f"Open-PR inventory page {page} is not JSON") from error
        if not isinstance(rows, list) or len(rows) > page_size:
            raise ProviderError(f"Open-PR inventory page {page} is not a bounded array")
        for row in rows:
            if not isinstance(row, dict):
                raise ProviderError(f"Open-PR inventory page {page} contains a non-object")
            number = row.get("number")
            pr_url = row.get("html_url")
            created_at = row.get("created_at")
            if (
                type(number) is not int or number <= 0
                or row.get("state") != "open"
                or row.get("merged") is True
                or not isinstance(pr_url, str) or not pr_url
                or not isinstance(created_at, str) or not created_at
            ):
                raise ProviderError(f"Open-PR inventory page {page} contains invalid PR data")
            try:
                created = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
                address = urlsplit(pr_url)
                address_port = address.port
            except ValueError as error:
                raise ProviderError(
                    "Open-PR inventory has an invalid address or creation timestamp"
                ) from error
            address_scheme = address.scheme.lower()
            address_effective_port = address_port or (443 if address_scheme == "https" else 80)
            actual_path = address.path.rstrip("/")
            if expected_prefix:
                prefix_matches = actual_path.startswith(expected_prefix + "/")
                repo_tail = actual_path[len(expected_prefix):] if prefix_matches else ""
            else:
                prefix_matches = True
                repo_tail = actual_path
            if (
                created.tzinfo is None
                or address_scheme != expected_scheme
                or (address.hostname or "").lower() != expected_host
                or address_effective_port != expected_effective_port
                or address.username is not None or address.password is not None
                or address.query or address.fragment
                or not prefix_matches
                or repo_tail.lower() != f"/{repo}/pulls/{number}".lower()
            ):
                raise ProviderError("Open-PR inventory has an invalid PR address or timestamp")

            title = _gitea_optional_text(row.get("title"))
            raw_user = row.get("user")
            if raw_user is None:
                author = None
            elif isinstance(raw_user, dict):
                author = _gitea_optional_text(raw_user.get("login"))
            else:
                raise ProviderError(f"Open-PR inventory page {page} contains invalid author")

            raw_head = row.get("head")
            if raw_head is None:
                head_sha, head_ref = None, None
            elif isinstance(raw_head, dict):
                head_sha = _gitea_optional_text(raw_head.get("sha"))
                head_ref = _gitea_optional_text(raw_head.get("ref"), allow_empty=True)
            else:
                raise ProviderError(f"Open-PR inventory page {page} contains invalid head")

            raw_base = row.get("base")
            if raw_base is None:
                base_ref, base_sha = None, None
            elif isinstance(raw_base, dict):
                base_ref = _gitea_optional_text(raw_base.get("ref"), allow_empty=True)
                base_sha = _gitea_optional_text(raw_base.get("sha"), allow_empty=True)
                base_repo_obj = raw_base.get("repo")
                if base_repo_obj is not None:
                    if not isinstance(base_repo_obj, dict):
                        raise ProviderError(f"Open-PR inventory page {page} contains invalid base repo")
                    full_name = base_repo_obj.get("full_name")
                    if not isinstance(full_name, str) or full_name.lower() != repo.lower():
                        raise ProviderError(f"Open-PR inventory page {page} contains foreign base repo")
            else:
                raise ProviderError(f"Open-PR inventory page {page} contains invalid base")

            raw_body = row.get("body")
            if raw_body is not None and not isinstance(raw_body, str):
                raise ProviderError(f"Open-PR inventory page {page} contains invalid PR body")

            record: dict[str, Any] = {
                "number": number,
                "url": pr_url,
                "title": title,
                "created_at": created_at,
                "author": author,
                "head_sha": head_sha,
                "head_ref": head_ref,
                "base_ref": base_ref,
                "base_sha": base_sha,
            }
            if isinstance(raw_body, str) and raw_body:
                from ..pr_sweep_signals import parse_source_attribution

                parsed_attr = parse_source_attribution(raw_body)
                if parsed_attr is not None:
                    record["source_attribution"] = parsed_attr
            record["metadata_unknown"] = [
                key for key in ("title", "author", "head_sha") if record[key] is None
            ]
            if number in records:
                raise ProviderError("Open-PR pagination repeated a PR; inventory is incomplete")
            records[number] = record

        if total is not None:
            if len(records) > total:
                raise ProviderError(
                    "Gitea open-PR count contradicts acquired rows", transient=True,
                )
            if len(records) == total:
                return tuple(records.values())
            if not rows:
                raise ProviderError(
                    "Gitea open-PR inventory ended before expected total", transient=True,
                )
        elif not rows:
            return tuple(records.values())
    raise ProviderError("Open-PR inventory exceeded its page bound; inventory is incomplete")
