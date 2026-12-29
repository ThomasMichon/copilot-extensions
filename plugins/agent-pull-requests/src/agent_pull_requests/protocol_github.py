"""Standalone in-process GitHub & GitHub Enterprise protocol driver.

Talks directly to GitHub's GraphQL and REST v3 APIs (both ``api.github.com``
and self-hosted GitHub Enterprise endpoints derived from ``api_base``) without
delegating PR operations to ``agent-worktrees``.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any
from urllib.parse import quote, urlsplit

from .cli_convergence import CHECKS_QUERY, LIST_QUERY
from .github_contract import (
    ADD_THREAD_REPLY_MUTATION as _ADD_THREAD_REPLY_MUTATION,
    ENABLE_AUTO_MERGE_MUTATION as _ENABLE_AUTO_MERGE_MUTATION,
    MARK_READY_MUTATION as _MARK_READY_MUTATION,
    RESOLVE_THREAD_MUTATION as _RESOLVE_THREAD_MUTATION,
    RICH_STATUS_QUERY as _RICH_STATUS_QUERY,
    THREAD_COMMENTS_QUERY as _THREAD_COMMENTS_QUERY,
    THREAD_OWNER_QUERY as _THREAD_OWNER_QUERY,
    UNRESOLVE_THREAD_MUTATION as _UNRESOLVE_THREAD_MUTATION,
    WATCH_QUERY,
    parse_repo_slug,
)
from .github_rest_budget import (
    GitHubRestBudget,
    RestBudgetConfig,
    RestLane,
    normalize_github_rest_pull,
)
from .protocol_base import (
    ProtocolError,
    ResolvedToken,
    bearer_auth_header,
    effective_shadow_only,
    enforce_mutation_allowed,
    http_json_request,
    is_transient_status,
    normalize_review_event,
    reject_disallowed_mention,
    resolve_driver_token,
)
from .protocol_file_helpers import (
    fetch_github_diff as _fetch_github_diff,
    fetch_github_file as _fetch_github_file,
)
from .protocol_threads_helpers import (
    fetch_github_reviewers as _fetch_github_reviewers,
    fetch_github_threads as _fetch_github_threads,
)
from .review_request_guard import (
    GITHUB_CURRENT_HEAD_REVIEWS_QUERY,
    check_github_duplicate_review,
    no_reviewer_payload,
    normalize_reviewer_login,
    requested_review_payload,
)
from .repo_config import Protocol, ResolvedRepoConfig, _validate_api_base
from .watch_contract import PRSnapshot

_AUTOMATED_REVIEWER_LOGINS = {
    "copilot": "copilot-pull-request-reviewer[bot]",
}

_GITHUB_REVIEW_EVENT = {
    "APPROVED": "APPROVE",
    "CHANGES_REQUESTED": "REQUEST_CHANGES",
    "COMMENTED": "COMMENT",
}

_MERGE_METHODS = frozenset({"merge", "squash", "rebase"})


def github_endpoints(api_base: str) -> tuple[str, str]:
    """Return ``(rest_base, graphql_url)`` for github.com or GitHub Enterprise."""
    cleaned = _validate_api_base(api_base) if api_base else ""
    if not cleaned:
        return "https://api.github.com", "https://api.github.com/graphql"
    parsed = urlsplit(cleaned if "://" in cleaned else f"https://{cleaned}")
    scheme = parsed.scheme or "https"
    host = (parsed.hostname or "").lower()
    if not host:
        raise ProtocolError(f"invalid GitHub api_base: {api_base!r}")
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parsed.port}" if parsed.port is not None else host
    path = parsed.path.rstrip("/")
    if host in {"github.com", "api.github.com"} and not path:
        return "https://api.github.com", "https://api.github.com/graphql"
    if path.endswith("/api/v3"):
        prefix = path[:-3]  # ".../api"
        return f"{scheme}://{netloc}{path}", f"{scheme}://{netloc}{prefix}/graphql"
    if path:
        return f"{scheme}://{netloc}{path}", f"{scheme}://{netloc}{path}/graphql"
    if host.endswith(".ghe.com"):
        if host.startswith("api."):
            return f"{scheme}://{netloc}", f"{scheme}://{netloc}/graphql"
        return f"{scheme}://api.{netloc}", f"{scheme}://api.{netloc}/graphql"
    return f"{scheme}://{netloc}/api/v3", f"{scheme}://{netloc}/api/graphql"


def _error_detail(payload: Any) -> str:
    if isinstance(payload, dict):
        msg = payload.get("message")
        errors = payload.get("errors")
        if isinstance(msg, str) and msg.strip():
            return msg.strip()
        if isinstance(errors, list) and errors:
            first = errors[0]
            if isinstance(first, dict) and isinstance(first.get("message"), str):
                return str(first["message"]).strip()
            return str(first)
    return str(payload)[:300]


class GitHubProtocolDriver:
    """In-process standalone GitHub/GHE pull-request protocol driver."""

    protocol: Protocol = "github"

    def __init__(
        self,
        *,
        shadow_only: bool = False,
        rest_budget: GitHubRestBudget | None = None,
    ) -> None:
        if type(shadow_only) is not bool:
            raise ValueError("shadow_only must be a boolean")
        self.shadow_only = shadow_only
        self.rest_budget = rest_budget or GitHubRestBudget(RestBudgetConfig.from_env())

    def _enforce(self, action: str, config: ResolvedRepoConfig, *, call_flag: bool = False) -> None:
        enforce_mutation_allowed(
            action, provider="github",
            shadow_only=effective_shadow_only(self.shadow_only, config.shadow_only, call_flag),
        )

    def _headers(self, token: ResolvedToken, *, accept: str = "application/vnd.github+json") -> dict[str, str]:
        return {
            "Authorization": bearer_auth_header(token.value),
            "Accept": accept,
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def _token(self, config: ResolvedRepoConfig, token: ResolvedToken | None) -> ResolvedToken:
        return token if token is not None else resolve_driver_token(config)

    def resolve_token(
        self, config: ResolvedRepoConfig, *, token: ResolvedToken | None = None,
    ) -> ResolvedToken:
        return self._token(config, token)

    def is_private_repository(self, repo: str, *, config: ResolvedRepoConfig) -> bool:
        owner, name = parse_repo_slug(repo)
        status, data = self._rest(
            "GET", f"/repos/{owner}/{name}", config=config, token=self._token(config, None),
        )
        return (status == 200 and isinstance(data, dict) and data.get("private") is True
                and str(data.get("full_name")).casefold() == repo.casefold())

    def _graphql(
        self,
        query: str,
        variables: dict[str, Any],
        *,
        config: ResolvedRepoConfig,
        token: ResolvedToken,
    ) -> dict[str, Any]:
        _, gql_url = github_endpoints(config.api_base)
        status, payload, _ = http_json_request(
            "POST",
            gql_url,
            headers=self._headers(token),
            json_body={"query": query, "variables": variables},
        )
        if status < 200 or status >= 300:
            raise ProtocolError(
                f"GitHub GraphQL error (HTTP {status}): {_error_detail(payload)}",
                transient=is_transient_status(status),
                http_status=status,
            )
        if not isinstance(payload, dict):
            raise ProtocolError("GitHub GraphQL returned non-object response", http_status=status)
        errors = payload.get("errors")
        if isinstance(errors, list) and errors:
            raise ProtocolError(
                f"GitHub GraphQL query failed: {_error_detail(payload)}",
                transient=False,
                http_status=status,
            )
        return payload

    def _rest(
        self, method: str, path: str, *, config: ResolvedRepoConfig, token: ResolvedToken,
        json_body: Any | None = None, accept: str = "application/vnd.github+json",
        lane: RestLane = "read", enforce_budget: bool | None = None,
        enforce_cooldown: bool | None = None,
    ) -> tuple[int, Any]:
        rest_base, _ = github_endpoints(config.api_base)
        return self.rest_budget.request_json(
            method, f"{rest_base}{path}", rest_base=rest_base, token=token,
            headers=self._headers(token, accept=accept), json_body=json_body,
            accept=accept, lane=lane, enforce_budget=enforce_budget,
            enforce_cooldown=enforce_cooldown, http_call=http_json_request,
        )

    def poll_pull_rest(
        self, repo: str, number: int, *, config: ResolvedRepoConfig,
        token: ResolvedToken | None = None, lane: RestLane = "watch",
    ) -> dict[str, Any]:
        owner, name = parse_repo_slug(repo)
        path = f"/repos/{quote(owner, safe='')}/{quote(name, safe='')}/pulls/{number}"
        tok = self._token(config, token)
        status, data = self._rest("GET", path, config=config, token=tok, lane=lane)
        return normalize_github_rest_pull(repo, number, status, data)

    def _require_pr_node(self, payload: dict[str, Any], repo: str, number: int) -> dict[str, Any]:
        repository = (payload.get("data") or {}).get("repository")
        pr = repository.get("pullRequest") if isinstance(repository, dict) else None
        if not isinstance(pr, dict):
            raise ProtocolError(f"GitHub did not return pull request #{number} for {repo}")
        return pr

    def get_snapshot(
        self,
        repo: str,
        number: int,
        *,
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> PRSnapshot:
        owner, name = parse_repo_slug(repo)
        tok = self._token(config, token)
        payload = self._graphql(
            WATCH_QUERY,
            {"owner": owner, "name": name, "number": number},
            config=config,
            token=tok,
        )
        pr = self._require_pr_node(payload, repo, number)
        commits = pr.get("commits") or {}
        nodes = commits.get("nodes") or []
        checks_state = ""
        if nodes and isinstance(nodes[0], dict):
            commit = nodes[0].get("commit") or {}
            rollup = commit.get("statusCheckRollup") or {}
            checks_state = str(rollup.get("state") or "").lower()
        raw_state = str(pr.get("state") or "OPEN").upper()
        merged = bool(pr.get("merged", False)) or raw_state == "MERGED"
        pr_state = "closed" if merged or raw_state == "CLOSED" else "open"
        observation: dict[str, Any] | None = None
        raw_reviews = pr.get("reviews")
        if isinstance(raw_reviews, dict) and isinstance(raw_reviews.get("nodes"), list):
            nodes_list = [r for r in raw_reviews["nodes"] if isinstance(r, dict)]
            digest = hashlib.sha256(json.dumps(nodes_list, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
            commented = [r for r in nodes_list if str(r.get("state") or "").upper() == "COMMENTED"]
            comment_digest = hashlib.sha256(json.dumps(commented, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
            approved_ids = sorted(str(r["id"]) for r in nodes_list if str(r.get("state") or "").upper() == "APPROVED" and r.get("id"))
            changes_ids = sorted(str(r["id"]) for r in nodes_list if str(r.get("state") or "").upper() == "CHANGES_REQUESTED" and r.get("id"))
            observation = {
                "fingerprints": {"approvals": digest, "comments": comment_digest},
                "approved_review_ids": approved_ids,
                "changes_requested_review_ids": changes_ids,
            }
        return PRSnapshot(
            pr_state=pr_state,
            merged=merged,
            head_sha=str(pr.get("headRefOid") or ""),
            mergeable=str(pr.get("mergeable") or ""),
            review_decision=str(pr.get("reviewDecision") or ""),
            checks_state=checks_state,
            updated_at=str(pr.get("updatedAt") or ""),
            provider="github",
            observation=observation,
        )

    def get_status(
        self,
        repo: str,
        number: int,
        *,
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]:
        owner, name = parse_repo_slug(repo)
        tok = self._token(config, token)
        payload = self._graphql(
            _RICH_STATUS_QUERY,
            {"owner": owner, "name": name, "number": number},
            config=config,
            token=tok,
        )
        pr = self._require_pr_node(payload, repo, number)
        author_obj = pr.get("author") or {}
        head_repo_obj = pr.get("headRepository") or {}
        labels_nodes = ((pr.get("labels") or {}).get("nodes") or [])
        labels = [
            str(lbl["name"])
            for lbl in labels_nodes
            if isinstance(lbl, dict) and isinstance(lbl.get("name"), str)
        ]
        reviewers, reviewers_truncated = _fetch_github_reviewers(
            self, owner, name, number, pr, config=config, token=tok,
        )
        return {
            "repo": repo,
            "number": int(pr.get("number", number)),
            "node_id": str(pr.get("id") or ""),
            "title": str(pr.get("title") or ""),
            "body": str(pr.get("body") or ""),
            "url": str(pr.get("url") or ""),
            "state": str(pr.get("state") or ""),
            "isDraft": bool(pr.get("isDraft", False)),
            "isCrossRepository": bool(pr.get("isCrossRepository", False)),
            "headRepository": (
                str(head_repo_obj.get("nameWithOwner") or "")
                if isinstance(head_repo_obj, dict)
                else ""
            ),
            "mergeable": str(pr.get("mergeable") or ""),
            "mergeStateStatus": str(pr.get("mergeStateStatus") or ""),
            "reviewDecision": str(pr.get("reviewDecision") or ""),
            "reviewers": reviewers,
            "reviewers_truncated": reviewers_truncated,
            "headRefName": str(pr.get("headRefName") or ""),
            "baseRefName": str(pr.get("baseRefName") or ""),
            "headRefOid": str(pr.get("headRefOid") or ""),
            "target_sha": str(pr.get("baseRefOid") or ""),
            "updatedAt": str(pr.get("updatedAt") or ""),
            "author": str(author_obj.get("login") or "") if isinstance(author_obj, dict) else "",
            "labels": labels,
            "provider": "github",
            "transport": "direct-github",
        }

    def list_pulls(
        self,
        repo: str,
        *,
        state: str = "open",
        limit: int = 30,
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> list[dict[str, Any]]:
        owner, name = parse_repo_slug(repo)
        if limit < 1 or limit > 100:
            raise ProtocolError("limit must be between 1 and 100")
        state_map: dict[str, list[str]] = {
            "open": ["OPEN"],
            "closed": ["CLOSED", "MERGED"],
            "merged": ["MERGED"],
            "all": ["OPEN", "CLOSED", "MERGED"],
        }
        states = state_map.get(state.strip().lower())
        if states is None:
            raise ProtocolError(f"unsupported state filter: {state!r}")
        tok = self._token(config, token)
        payload = self._graphql(
            LIST_QUERY,
            {"owner": owner, "name": name, "limit": limit, "states": states},
            config=config,
            token=tok,
        )
        repository = (payload.get("data") or {}).get("repository")
        prs = ((repository.get("pullRequests") or {}).get("nodes") or []) if isinstance(repository, dict) else []
        results: list[dict[str, Any]] = []
        for item in prs:
            if not isinstance(item, dict):
                continue
            author_obj = item.get("author") or {}
            results.append({
                "repo": repo,
                "number": int(item.get("number") or 0),
                "title": str(item.get("title") or ""),
                "url": str(item.get("url") or ""),
                "state": str(item.get("state") or ""),
                "isDraft": bool(item.get("isDraft", False)),
                "mergeable": str(item.get("mergeable") or ""),
                "reviewDecision": str(item.get("reviewDecision") or ""),
                "headRefName": str(item.get("headRefName") or ""),
                "baseRefName": str(item.get("baseRefName") or ""),
                "headRefOid": str(item.get("headRefOid") or ""),
                "updatedAt": str(item.get("updatedAt") or ""),
                "author": str(author_obj.get("login") or "") if isinstance(author_obj, dict) else "",
                "provider": "github",
            })
        return results

    def get_checks(
        self,
        repo: str,
        number: int,
        *,
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]:
        owner, name = parse_repo_slug(repo)
        tok = self._token(config, token)
        checks: list[dict[str, Any]] = []
        rollup_state = ""
        head_sha = ""
        cursor: str | None = None
        for _ in range(20):
            payload = self._graphql(
                CHECKS_QUERY,
                {"owner": owner, "name": name, "number": number, "cursor": cursor},
                config=config,
                token=tok,
            )
            pr = self._require_pr_node(payload, repo, number)
            head_sha = str(pr.get("headRefOid") or head_sha)
            nodes = (pr.get("commits") or {}).get("nodes") or []
            if not nodes or not isinstance(nodes[0], dict):
                break
            rollup = ((nodes[0].get("commit") or {}).get("statusCheckRollup") or {})
            rollup_state = str(rollup.get("state") or rollup_state).lower()
            contexts = rollup.get("contexts") or {}
            for ctx in contexts.get("nodes") or []:
                if not isinstance(ctx, dict):
                    continue
                if ctx.get("__typename") == "CheckRun":
                    checks.append({
                        "name": str(ctx.get("name") or ""),
                        "status": str(ctx.get("status") or "").lower(),
                        "conclusion": str(ctx.get("conclusion") or "").lower(),
                        "url": str(ctx.get("detailsUrl") or ""),
                        "kind": "check_run",
                    })
                else:
                    checks.append({
                        "name": str(ctx.get("context") or ""),
                        "status": str(ctx.get("state") or "").lower(),
                        "conclusion": str(ctx.get("state") or "").lower(),
                        "url": str(ctx.get("targetUrl") or ""),
                        "kind": "status_context",
                    })
            page_info = contexts.get("pageInfo") or {}
            if not page_info.get("hasNextPage") or not page_info.get("endCursor"):
                break
            cursor = str(page_info["endCursor"])
        return {
            "repo": repo,
            "number": number,
            "head_sha": head_sha,
            "state": rollup_state,
            "checks": checks,
            "provider": "github",
        }

    def get_diff(
        self, repo: str, number: int, *, paths: tuple[str, ...] = (),
        config: ResolvedRepoConfig, token: ResolvedToken | None = None,
    ) -> dict[str, Any]:
        return _fetch_github_diff(self, repo, number, paths=paths, config=config, token=token)

    def get_file(
        self, repo: str, number: int | None, path: str, *, ref: str = "head",
        start_line: int | None = None, end_line: int | None = None,
        max_bytes: int = 262_144, config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]:
        return _fetch_github_file(
            self, repo, number, path, ref=ref, start_line=start_line,
            end_line=end_line, max_bytes=max_bytes, config=config, token=token,
        )

    def get_threads(
        self,
        repo: str,
        number: int,
        *,
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]:
        return _fetch_github_threads(self, repo, number, config=config, token=token)

    @staticmethod
    def _decode_thread_comments(nodes: list[Any]) -> list[dict[str, Any]]:
        decoded: list[dict[str, Any]] = []
        for c in nodes:
            if not isinstance(c, dict):
                continue
            author = c.get("author") or {}
            decoded.append({
                "id": str(c.get("id") or ""),
                "author": str(author.get("login") or "") if isinstance(author, dict) else "",
                "body": str(c.get("body") or ""),
                "created_at": str(c.get("createdAt") or ""),
                "updated_at": str(c.get("updatedAt") or ""),
            })
        return decoded

    def _paginate_thread_comments(
        self,
        thread_id: str,
        initial_cursor: str,
        *,
        config: ResolvedRepoConfig,
        token: ResolvedToken,
    ) -> tuple[list[dict[str, Any]], bool]:
        collected: list[dict[str, Any]] = []
        cursor: str | None = initial_cursor
        for _ in range(20):
            payload = self._graphql(
                _THREAD_COMMENTS_QUERY,
                {"threadId": thread_id, "cursor": cursor},
                config=config,
                token=token,
            )
            node = (payload.get("data") or {}).get("node")
            if not isinstance(node, dict):
                return collected, True
            conn = node.get("comments") or {}
            collected.extend(self._decode_thread_comments(conn.get("nodes") or []))
            page_info = conn.get("pageInfo") or {}
            if not page_info.get("hasNextPage") or not page_info.get("endCursor"):
                return collected, False
            cursor = str(page_info["endCursor"])
        return collected, True

    def create_pull(
        self,
        repo: str,
        *,
        head: str,
        base: str,
        title: str,
        body: str = "",
        draft: bool = False,
        labels: tuple[str, ...] = (),
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]:
        self._enforce("create_pull", config)
        reject_disallowed_mention(title, what="PR title")
        reject_disallowed_mention(body, what="PR description")
        owner, name = parse_repo_slug(repo)
        tok = self._token(config, token)
        status, data = self._rest(
            "POST",
            f"/repos/{quote(owner, safe='')}/{quote(name, safe='')}/pulls",
            config=config,
            token=tok,
            json_body={
                "head": head,
                "base": base,
                "title": title,
                "body": body,
                "draft": bool(draft),
            },
        )
        if status not in (200, 201) or not isinstance(data, dict):
            raise ProtocolError(
                f"GitHub PR create failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status),
                http_status=status,
            )
        number = int(data["number"])
        label_error = ""
        wanted = [lbl for lbl in labels if lbl]
        if wanted:
            lbl_status, lbl_payload = self._rest(
                "POST",
                f"/repos/{quote(owner, safe='')}/{quote(name, safe='')}/issues/{number}/labels",
                config=config,
                token=tok,
                json_body={"labels": wanted},
                enforce_budget=False,
                enforce_cooldown=False,
            )
            if lbl_status not in (200, 201):
                label_error = f"label attach failed (HTTP {lbl_status}): {_error_detail(lbl_payload)}"
        return {
            "repo": repo,
            "number": number,
            "title": str(data.get("title") or title),
            "url": str(data.get("html_url") or ""),
            "head": head,
            "base": base,
            "head_sha": str((data.get("head") or {}).get("sha") or ""),
            "isDraft": bool(data.get("draft", draft)),
            "label_error": label_error,
            "provider": "github",
        }

    def update_pull(
        self,
        repo: str,
        number: int,
        *,
        title: str | None = None,
        body: str | None = None,
        base: str | None = None,
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]:
        self._enforce("update_pull", config)
        patch: dict[str, Any] = {}
        if title is not None:
            reject_disallowed_mention(title, what="PR title")
            patch["title"] = title
        if body is not None:
            reject_disallowed_mention(body, what="PR description")
            patch["body"] = body
        if base is not None:
            patch["base"] = base
        if not patch:
            raise ProtocolError("update_pull requires at least one of title, body, or base")
        owner, name = parse_repo_slug(repo)
        tok = self._token(config, token)
        status, data = self._rest(
            "PATCH",
            f"/repos/{quote(owner, safe='')}/{quote(name, safe='')}/pulls/{number}",
            config=config,
            token=tok,
            json_body=patch,
        )
        if status != 200 or not isinstance(data, dict):
            raise ProtocolError(
                f"GitHub PR #{number} update failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status),
                http_status=status,
            )
        return {
            "repo": repo,
            "number": number,
            "title": str(data.get("title") or ""),
            "url": str(data.get("html_url") or ""),
            "base": str((data.get("base") or {}).get("ref") or ""),
            "provider": "github",
        }

    def merge_pull(
        self,
        repo: str,
        number: int,
        *,
        method: str = "squash",
        auto: bool = False,
        delete_branch: bool = True,
        expected_head_sha: str = "",
        automerge_label: str = "",
        bypass_policy: bool = False,
        bypass_reason: str = "",
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]:
        self._enforce("merge_pull", config)
        _ = (bypass_policy, bypass_reason)
        norm_method = method.strip().lower()
        if norm_method not in _MERGE_METHODS:
            raise ProtocolError(f"unsupported merge method {method!r}")
        owner, name = parse_repo_slug(repo)
        tok = self._token(config, token)
        if automerge_label and not auto:
            lbl_status, lbl_data = self._rest(
                "POST",
                f"/repos/{quote(owner, safe='')}/{quote(name, safe='')}/issues/{number}/labels",
                config=config,
                token=tok,
                json_body={"labels": [automerge_label]},
            )
            if lbl_status not in (200, 201):
                raise ProtocolError(
                    f"GitHub label consent failed (HTTP {lbl_status}): {_error_detail(lbl_data)}",
                    transient=is_transient_status(lbl_status),
                    http_status=lbl_status,
                )
            return {
                "repo": repo,
                "number": number,
                "method": norm_method,
                "auto": False,
                "consent_label": automerge_label,
                "merged": False,
                "provider": "github",
            }
        if auto:
            st = self.get_status(repo, number, config=config, token=tok)
            pr_id = st.get("node_id") or ""
            if not pr_id:
                raise ProtocolError(f"could not resolve GraphQL node ID for {repo}#{number}")
            variables: dict[str, Any] = {
                "prId": pr_id,
                "method": norm_method.upper(),
                "expectedHeadOid": expected_head_sha or None,
            }
            self._graphql(_ENABLE_AUTO_MERGE_MUTATION, variables, config=config, token=tok)
            return {
                "repo": repo,
                "number": number,
                "method": norm_method,
                "auto": True,
                "merged": False,
                "provider": "github",
            }
        merge_body: dict[str, Any] = {"merge_method": norm_method}
        if expected_head_sha:
            merge_body["sha"] = expected_head_sha
        head_ref = ""
        can_delete_same_repo_branch = False
        if delete_branch:
            st = self.get_status(repo, number, config=config, token=tok)
            head_ref = str(st.get("headRefName") or "")
            is_cross = bool(st.get("isCrossRepository", False))
            head_repo = str(st.get("headRepository") or "")
            # Only delete the branch on {owner}/{name} when verified to belong to the base repo.
            can_delete_same_repo_branch = (
                bool(head_ref)
                and not is_cross
                and (not head_repo or head_repo.casefold() == repo.casefold())
            )
        status, data = self._rest(
            "PUT",
            f"/repos/{quote(owner, safe='')}/{quote(name, safe='')}/pulls/{number}/merge",
            config=config,
            token=tok,
            json_body=merge_body,
        )
        if status != 200 or not isinstance(data, dict) or not data.get("merged"):
            raise ProtocolError(
                f"GitHub PR #{number} merge failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status),
                http_status=status,
            )
        branch_deleted = False
        if can_delete_same_repo_branch:
            ref_path = (
                f"/repos/{quote(owner, safe='')}/{quote(name, safe='')}"
                f"/git/refs/heads/{quote(head_ref, safe='/')}"
            )
            del_status, _ = self._rest(
                "DELETE", ref_path, config=config, token=tok,
                enforce_budget=False, enforce_cooldown=False,
            )
            if del_status in (200, 204):
                branch_deleted = True
            elif del_status == 422:
                # HTTP 422 can mean either "already deleted" or "ref cannot be deleted";
                # confirm absence via GET before reporting branch_deleted=True.
                check_status, _ = self._rest(
                    "GET", ref_path, config=config, token=tok,
                    enforce_budget=False, enforce_cooldown=False,
                )
                branch_deleted = check_status == 404
        return {
            "repo": repo,
            "number": number,
            "method": norm_method,
            "auto": False,
            "merged": True,
            "sha": str(data.get("sha") or ""),
            "message": str(data.get("message") or ""),
            "branch_deleted": branch_deleted,
            "provider": "github",
        }

    def close_pull(
        self,
        repo: str,
        number: int,
        *,
        comment: str = "",
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]:
        self._enforce("close_pull", config)
        owner, name = parse_repo_slug(repo)
        tok = self._token(config, token)
        comment_warning = ""
        if comment.strip():
            try:
                self.post_comment(repo, number, comment, config=config, token=tok)
            except ProtocolError as exc:
                comment_warning = str(exc)
        status, data = self._rest(
            "PATCH",
            f"/repos/{quote(owner, safe='')}/{quote(name, safe='')}/pulls/{number}",
            config=config,
            token=tok,
            json_body={"state": "closed"},
        )
        if status != 200:
            raise ProtocolError(
                f"GitHub PR #{number} close failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status),
                http_status=status,
            )
        return {
            "repo": repo,
            "number": number,
            "state": "closed",
            "comment_warning": comment_warning,
            "provider": "github",
        }

    def mark_ready(
        self,
        repo: str,
        number: int,
        *,
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]:
        self._enforce("mark_ready", config)
        tok = self._token(config, token)
        st = self.get_status(repo, number, config=config, token=tok)
        if not st.get("isDraft"):
            raise ProtocolError(f"PR #{number} in {repo} is not in draft state")
        pr_id = st.get("node_id") or ""
        if not pr_id:
            raise ProtocolError(f"could not resolve GraphQL node ID for {repo}#{number}")
        self._graphql(_MARK_READY_MUTATION, {"prId": pr_id}, config=config, token=tok)
        return {"repo": repo, "number": number, "isDraft": False, "provider": "github"}

    def verify_thread_owner(
        self, repo: str, number: int, thread_id: str, *,
        config: ResolvedRepoConfig, token: ResolvedToken | None = None,
    ) -> str:
        from .protocol_review_writes import validate_provider_thread_id
        try:
            tid = validate_provider_thread_id(thread_id, protocol="github")
        except ValueError as exc:
            raise ProtocolError(str(exc)) from None
        tok = self._token(config, token)
        owner_payload = self._graphql(
            _THREAD_OWNER_QUERY, {"threadId": tid}, config=config, token=tok,
        )
        node = (owner_payload.get("data") or {}).get("node")
        pr_obj = node.get("pullRequest") if isinstance(node, dict) else None
        repo_obj = pr_obj.get("repository") if isinstance(pr_obj, dict) else None
        actual_repo = str(repo_obj.get("nameWithOwner") or "") if isinstance(repo_obj, dict) else ""
        actual_number = pr_obj.get("number") if isinstance(pr_obj, dict) else None
        if (
            not actual_repo
            or actual_repo.casefold() != repo.casefold()
            or type(actual_number) is not int
            or actual_number != number
        ):
            raise ProtocolError(
                f"GitHub review thread {tid!r} does not belong to {repo}#{number} "
                f"(belongs to {actual_repo or 'unknown'}#{actual_number}); refusing mutation"
            )
        return tid

    def post_comment(
        self, repo: str, number: int, body: str, *,
        path: str | None = None, line: int | None = None, end_line: int | None = None,
        side: str | None = None, thread_id: str | None = None, commit_sha: str = "",
        config: ResolvedRepoConfig, token: ResolvedToken | None = None, shadow_only: bool = False,
    ) -> dict[str, Any]:
        self._enforce("post_comment", config, call_flag=shadow_only)
        from .protocol_review_writes import build_github_review_comment, validate_comment_target
        reject_disallowed_mention(body, what="comment")
        try:
            mode, anchor, raw_tid = validate_comment_target(
                path=path, line=line, end_line=end_line, side=side, thread_id=thread_id,
            )
        except ValueError as exc:
            raise ProtocolError(str(exc)) from None
        if mode == "reply":
            assert raw_tid is not None
            tok = self._token(config, token)
            tid = self.verify_thread_owner(repo, number, raw_tid, config=config, token=tok)
            resp = self._graphql(
                _ADD_THREAD_REPLY_MUTATION, {"threadId": tid, "body": body}, config=config, token=tok,
            )
            reply = ((resp.get("data") or {}).get("addPullRequestReviewThreadReply") or {}).get("comment") or {}
            return {
                "repo": repo, "number": number, "thread_id": tid,
                "comment_id": str(reply.get("id") or ""), "url": str(reply.get("url") or ""),
                "mode": "reply", "provider": "github",
            }
        if mode == "inline":
            assert anchor is not None
            gh_comment = build_github_review_comment(anchor, body)
            res = self.submit_review(
                repo, number, event="COMMENTED", body="", commit_sha=commit_sha,
                comments=(gh_comment,), config=config, token=token,
            )
            return {
                "repo": repo, "number": number, "review_id": res["review_id"], "url": res.get("url", ""),
                "path": anchor["path"], "line": anchor["line"], "end_line": anchor["end_line"],
                "side": anchor["side"], "mode": "inline", "provider": "github",
            }
        owner, name = parse_repo_slug(repo)
        tok = self._token(config, token)
        status, data = self._rest(
            "POST",
            f"/repos/{quote(owner, safe='')}/{quote(name, safe='')}/issues/{number}/comments",
            config=config, token=tok, json_body={"body": body},
        )
        if status not in (200, 201) or not isinstance(data, dict):
            raise ProtocolError(
                f"GitHub comment failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status), http_status=status,
            )
        return {
            "repo": repo, "number": number, "comment_id": str(data.get("id") or ""),
            "url": str(data.get("html_url") or ""), "provider": "github",
        }

    def submit_review(
        self, repo: str, number: int, *, event: str, body: str = "", commit_sha: str = "",
        comments: tuple[dict[str, Any], ...] = (), config: ResolvedRepoConfig,
        token: ResolvedToken | None = None, shadow_only: bool = False,
    ) -> dict[str, Any]:
        self._enforce("submit_review", config, call_flag=shadow_only)
        from .protocol_review_writes import normalize_github_review_comments
        canonical = normalize_review_event(event)
        if body:
            reject_disallowed_mention(body, what="review")
        normalized_comments = normalize_github_review_comments(comments) if comments else []
        owner, name = parse_repo_slug(repo)
        tok = self._token(config, token)
        payload: dict[str, Any] = {"event": _GITHUB_REVIEW_EVENT[canonical]}
        if body:
            payload["body"] = body
        if commit_sha:
            payload["commit_id"] = commit_sha
        if normalized_comments:
            payload["comments"] = normalized_comments
        status, data = self._rest(
            "POST",
            f"/repos/{quote(owner, safe='')}/{quote(name, safe='')}/pulls/{number}/reviews",
            config=config, token=tok, json_body=payload,
        )
        if status not in (200, 201) or not isinstance(data, dict):
            raise ProtocolError(
                f"GitHub review submission failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status), http_status=status,
            )
        return {
            "repo": repo, "number": number, "review_id": str(data.get("id") or ""),
            "state": canonical, "url": str(data.get("html_url") or ""), "provider": "github",
        }

    def set_thread_resolved(
        self, repo: str, number: int, thread_id: str, *, resolved: bool,
        resolution_status: str | None = None, config: ResolvedRepoConfig, token: ResolvedToken | None = None,
    ) -> dict[str, Any]:
        self._enforce("set_thread_resolved", config)
        if resolution_status is not None and resolution_status.strip().lower() not in {"", "fixed"}:
            raise ProtocolError(
                f"GitHub thread resolution does not support --status {resolution_status!r}; "
                "omit --status or use 'fixed'"
            )
        tok = self._token(config, token)
        tid = self.verify_thread_owner(repo, number, thread_id, config=config, token=tok)
        mutation = _RESOLVE_THREAD_MUTATION if resolved else _UNRESOLVE_THREAD_MUTATION
        self._graphql(mutation, {"threadId": tid}, config=config, token=tok)
        return {
            "repo": repo, "number": number, "thread_id": tid,
            "is_resolved": resolved, "provider": "github",
        }

    def request_review(
        self, repo: str, number: int, *, reviewer: str = "",
        config: ResolvedRepoConfig, token: ResolvedToken | None = None,
    ) -> dict[str, Any]:
        self._enforce("request_review", config)
        chosen = normalize_reviewer_login(reviewer or config.reviewer)
        if not chosen:
            return no_reviewer_payload(repo, number, "github")
        login = _AUTOMATED_REVIEWER_LOGINS.get(chosen.lower(), chosen)
        owner, name = parse_repo_slug(repo)
        tok = self._token(config, token)
        refusal = check_github_duplicate_review(
            lambda cursor: self._graphql(
                GITHUB_CURRENT_HEAD_REVIEWS_QUERY,
                {"owner": owner, "name": name, "number": number, "cursor": cursor},
                config=config, token=tok,
            ),
            repo=repo, number=number, reviewer=login,
        )
        if refusal is not None:
            return refusal
        status, data = self._rest(
            "POST", f"/repos/{quote(owner, safe='')}/{quote(name, safe='')}/pulls/{number}/requested_reviewers",
            config=config, token=tok, json_body={"reviewers": [login]},
        )
        if status not in (200, 201):
            raise ProtocolError(
                f"GitHub review request failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status), http_status=status,
            )
        return requested_review_payload(repo, number, login, "github")


__all__ = ["GitHubProtocolDriver", "github_endpoints"]
