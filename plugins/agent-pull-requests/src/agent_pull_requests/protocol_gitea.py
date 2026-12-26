"""Standalone in-process Gitea REST v1 protocol driver.

Speaks directly to ``{api_base}/api/v1/...`` over in-process HTTPS without
delegating PR operations to ``agent-worktrees``.
"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any
from urllib.parse import quote

from .github_contract import parse_repo_slug
from .protocol_base import (
    ProtocolError,
    ResolvedToken,
    effective_shadow_only,
    enforce_mutation_allowed,
    ensure_wip_title,
    gitea_token_auth_header,
    http_json_request,
    is_transient_status,
    normalize_review_event,
    reject_disallowed_mention,
    resolve_driver_token,
    strip_wip_title,
)
from .protocol_file_helpers import (
    fetch_gitea_diff as _fetch_gitea_diff,
    fetch_gitea_file as _fetch_gitea_file,
)
from .protocol_threads_helpers import normalize_gitea_reviewers as _normalize_gitea_reviewers
from .review_request_guard import (
    gitea_duplicate_review_refusal,
    no_reviewer_payload,
    normalize_reviewer_login,
    requested_review_payload,
)
from .repo_config import Protocol, ResolvedRepoConfig, _validate_api_base
from .watch_contract import PRSnapshot

_GITEA_REVIEW_EVENT = {
    "APPROVED": "APPROVED",
    "CHANGES_REQUESTED": "REQUEST_CHANGES",
    "COMMENTED": "COMMENT",
}
_MERGE_METHODS = frozenset({"merge", "squash", "rebase"})
_IGNORED_REVIEW_STATES = frozenset({"PENDING", "REQUEST_REVIEW"})
_COMMENT_REVIEW_STATES = frozenset({"COMMENT", "COMMENTED"})


def _error_detail(payload: Any) -> str:
    if isinstance(payload, dict):
        msg = payload.get("message")
        if isinstance(msg, str) and msg.strip():
            return msg.strip()
    return str(payload)[:300]


def _derive_gitea_review_summary(reviews: list[dict[str, Any]], head_sha: str = "") -> tuple[str, bool]:
    """Reduce non-dismissed Gitea reviews to ``(decision, head_approved)``."""
    latest_by_user: dict[str, tuple[int, str, str]] = {}
    for review in reviews:
        if not isinstance(review, dict) or review.get("dismissed"):
            continue
        state = str(review.get("state") or "").upper()
        if state in _IGNORED_REVIEW_STATES or state in _COMMENT_REVIEW_STATES:
            continue
        user_obj = review.get("user")
        login = str(user_obj.get("login") or "").casefold() if isinstance(user_obj, dict) else ""
        rid = int(review.get("id") or 0)
        cid = str(review.get("commit_id") or "").strip().lower()
        prev = latest_by_user.get(login)
        if prev is None or rid >= prev[0]:
            latest_by_user[login] = (rid, state, cid)
    states = {st for _, st, _ in latest_by_user.values()}
    if "REQUEST_CHANGES" in states or "CHANGES_REQUESTED" in states:
        return "CHANGES_REQUESTED", False
    if "APPROVED" in states:
        target = head_sha.strip().lower()
        return "APPROVED", bool(target) and any(st == "APPROVED" and cid == target for _, st, cid in latest_by_user.values())
    return "", False


def _derive_gitea_review_decision(reviews: list[dict[str, Any]]) -> str:
    return _derive_gitea_review_summary(reviews)[0]


def _review_fingerprint_observation(reviews: list[dict[str, Any]]) -> dict[str, Any]:
    summary = [
        {
            "id": r.get("id"),
            "state": r.get("state"),
            "commit_id": r.get("commit_id"),
            "dismissed": bool(r.get("dismissed", False)),
            "submitted_at": r.get("submitted_at"),
        }
        for r in reviews
        if isinstance(r, dict)
    ]
    digest = hashlib.sha256(json.dumps(summary, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    commented = [r for r in summary if str(r.get("state") or "").upper() == "COMMENT"]
    comment_digest = hashlib.sha256(json.dumps(commented, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    approved_ids = sorted(str(r["id"]) for r in summary if str(r.get("state") or "").upper() == "APPROVED" and not r.get("dismissed") and r.get("id"))
    changes_ids = sorted(str(r["id"]) for r in summary if str(r.get("state") or "").upper() == "REQUEST_CHANGES" and not r.get("dismissed") and r.get("id"))
    return {
        "fingerprints": {"approvals": digest, "comments": comment_digest},
        "approved_review_ids": approved_ids,
        "changes_requested_review_ids": changes_ids,
    }


class GiteaProtocolDriver:
    """In-process standalone Gitea REST v1 pull-request protocol driver."""

    protocol: Protocol = "gitea"

    def __init__(self, *, shadow_only: bool = False) -> None:
        if type(shadow_only) is not bool:
            raise ValueError("shadow_only must be a boolean")
        self.shadow_only = shadow_only

    def _enforce(self, action: str, config: ResolvedRepoConfig, *, call_flag: bool = False) -> None:
        enforce_mutation_allowed(
            action, provider="gitea",
            shadow_only=effective_shadow_only(self.shadow_only, config.shadow_only, call_flag),
        )

    def _api(self, config: ResolvedRepoConfig, path: str) -> str:
        base = _validate_api_base(config.api_base) if config.api_base else ""
        if not base:
            raise ProtocolError(
                f"Gitea driver requires api_base for {config.repo} "
                "(configure pr.api_base in repository config)"
            )
        return f"{base}/api/v1{path}"

    def _headers(self, token: ResolvedToken, *, accept: str = "application/json") -> dict[str, str]:
        return {
            "Authorization": gitea_token_auth_header(token.value),
            "Accept": accept,
        }

    def _token(self, config: ResolvedRepoConfig, token: ResolvedToken | None) -> ResolvedToken:
        return token if token is not None else resolve_driver_token(config)

    def resolve_token(
        self, config: ResolvedRepoConfig, *, token: ResolvedToken | None = None,
    ) -> ResolvedToken:
        return self._token(config, token)

    def _request_with_headers(
        self,
        method: str,
        path: str,
        *,
        config: ResolvedRepoConfig,
        token: ResolvedToken,
        json_body: Any | None = None,
        retries: int = 1,
    ) -> tuple[int, Any, dict[str, str]]:
        url = self._api(config, path)
        delay = 0.5
        last: tuple[int, Any, dict[str, str]] = (0, "", {})
        for attempt in range(1, max(1, retries) + 1):
            try:
                status, payload, resp_headers = http_json_request(
                    method, url, headers=self._headers(token), json_body=json_body,
                )
            except ProtocolError:
                if attempt >= retries:
                    raise
                time.sleep(delay)
                delay *= 2
                continue
            last = (status, payload, resp_headers)
            if not is_transient_status(status) or attempt >= retries:
                return last
            time.sleep(delay)
            delay *= 2
        return last

    def _request(
        self,
        method: str,
        path: str,
        *,
        config: ResolvedRepoConfig,
        token: ResolvedToken,
        json_body: Any | None = None,
        retries: int = 1,
    ) -> tuple[int, Any]:
        status, payload, _ = self._request_with_headers(
            method, path, config=config, token=token, json_body=json_body, retries=retries,
        )
        return status, payload

    def _repo_path(self, repo: str) -> str:
        owner, name = parse_repo_slug(repo)
        return f"/repos/{quote(owner, safe='')}/{quote(name, safe='')}"

    def is_private_repository(self, repo: str, *, config: ResolvedRepoConfig) -> bool:
        status, data = self._request(
            "GET", self._repo_path(repo), config=config, token=self._token(config, None), retries=2,
        )
        return (status == 200 and isinstance(data, dict) and data.get("private") is True
                and str(data.get("full_name")).casefold() == repo.casefold())

    def _all_reviews(
        self, repo: str, number: int, *, config: ResolvedRepoConfig, token: ResolvedToken,
    ) -> list[dict[str, Any]]:
        """Paginate Gitea PR reviews fail-closed until full exhaustion is proven.

        Never stops early on a short page (Gitea can clamp ``limit`` server-side).
        Honors ``X-Total-Count`` when present (refusing mid-pagination drift or
        count contradictions) and fails closed if the page bound is reached
        before exhaustion.
        """
        max_pages = 50
        reviews: list[dict[str, Any]] = []
        seen: set[int] = set()
        expected_total: int | None = None
        for page in range(1, max_pages + 1):
            status, batch, headers = self._request_with_headers(
                "GET",
                f"{self._repo_path(repo)}/pulls/{number}/reviews?limit=50&page={page}",
                config=config,
                token=token,
                retries=2,
            )
            if status != 200 or not isinstance(batch, list):
                raise ProtocolError(
                    f"Gitea PR #{number} reviews failed (HTTP {status}): {_error_detail(batch)}",
                    transient=is_transient_status(status),
                    http_status=status,
                )
            raw_count = headers.get("x-total-count", "").strip()
            page_total: int | None = None
            if raw_count:
                try:
                    page_total = int(raw_count)
                except ValueError as exc:
                    raise ProtocolError(
                        f"Gitea PR #{number} returned malformed X-Total-Count header {raw_count!r}"
                    ) from exc
                if page_total < 0:
                    raise ProtocolError(
                        f"Gitea PR #{number} returned negative X-Total-Count {page_total}"
                    )
            if page == 1:
                expected_total = page_total
            elif expected_total is not None and page_total != expected_total:
                raise ProtocolError(
                    f"Gitea PR #{number} review count changed mid-pagination "
                    f"({expected_total} -> {page_total}); refusing incomplete review history",
                    transient=True,
                )
            if not batch:
                if expected_total is not None and len(seen) < expected_total:
                    raise ProtocolError(
                        f"Gitea PR #{number} review history truncated: expected {expected_total}, "
                        f"received {len(seen)}",
                        transient=True,
                    )
                return reviews
            for item in batch:
                if not isinstance(item, dict):
                    raise ProtocolError(f"Gitea PR #{number} review page {page} contained non-object item")
                raw_id = item.get("id")
                if type(raw_id) is not int or raw_id < 1:
                    raise ProtocolError(f"Gitea PR #{number} review page {page} contained invalid review id")
                if raw_id in seen:
                    raise ProtocolError(
                        f"Gitea PR #{number} review pagination overlapped on id {raw_id}",
                        transient=True,
                    )
                seen.add(raw_id)
                reviews.append(item)
            if expected_total is not None:
                if len(seen) > expected_total:
                    raise ProtocolError(
                        f"Gitea PR #{number} review count contradicted rows ({len(seen)} > {expected_total})",
                        transient=True,
                    )
                if len(seen) == expected_total:
                    return reviews
        raise ProtocolError(
            f"Gitea PR #{number} review pagination reached {max_pages}-page bound without exhaustion; "
            "refusing to reduce incomplete review history"
        )

    def _commit_status(
        self, repo: str, head_sha: str, *, config: ResolvedRepoConfig, token: ResolvedToken,
    ) -> tuple[str, list[dict[str, Any]]]:
        if not head_sha:
            return "", []
        status, data = self._request(
            "GET",
            f"{self._repo_path(repo)}/commits/{quote(head_sha, safe='')}/status",
            config=config,
            token=token,
            retries=2,
        )
        if status == 404:
            return "", []
        if status != 200 or not isinstance(data, dict):
            raise ProtocolError(
                f"Gitea commit status failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status),
                http_status=status,
            )
        state = str(data.get("state") or "").lower()
        checks: list[dict[str, Any]] = []
        for item in data.get("statuses") or []:
            if not isinstance(item, dict):
                continue
            checks.append({
                "name": str(item.get("context") or ""),
                "status": str(item.get("status") or "").lower(),
                "conclusion": str(item.get("status") or "").lower(),
                "url": str(item.get("target_url") or ""),
                "description": str(item.get("description") or ""),
                "kind": "commit_status",
            })
        return state, checks

    def _all_repo_labels(
        self, repo: str, *, config: ResolvedRepoConfig, token: ResolvedToken | None = None,
    ) -> dict[str, int]:
        tok = token or self.resolve_token(config)
        by_name: dict[str, int] = {}
        for page in range(1, 21):
            status, batch = self._request(
                "GET",
                f"{self._repo_path(repo)}/labels?limit=50&page={page}",
                config=config,
                token=tok,
                retries=3,
            )
            if status != 200 or not isinstance(batch, list):
                raise ProtocolError(
                    f"Gitea label lookup failed (HTTP {status}) on page {page}: {_error_detail(batch)}",
                    transient=is_transient_status(status),
                    http_status=status,
                )
            if not batch:
                break
            for item in batch:
                if isinstance(item, dict) and item.get("name") and item.get("id") is not None:
                    by_name[str(item["name"]).casefold()] = int(item["id"])
        return by_name

    def _attach_labels(
        self,
        repo: str,
        number: int,
        labels: tuple[str, ...],
        *,
        config: ResolvedRepoConfig,
        token: ResolvedToken,
    ) -> str:
        wanted = [name for name in labels if name]
        if not wanted:
            return ""
        by_name = self._all_repo_labels(repo, config=config, token=token)
        resolved_ids: list[int] = []
        missing: list[str] = []
        for name in wanted:
            lid = by_name.get(name.casefold())
            if lid is None:
                missing.append(name)
            else:
                resolved_ids.append(lid)
        problems: list[str] = []
        if resolved_ids:
            status, data = self._request(
                "POST",
                f"{self._repo_path(repo)}/issues/{number}/labels",
                config=config,
                token=token,
                json_body={"labels": sorted(set(resolved_ids))},
                retries=3,
            )
            if status not in (200, 201):
                problems.append(f"label attach failed (HTTP {status}): {_error_detail(data)}")
        if missing:
            problems.append(f"labels not found in {repo}: {missing}")
        return "; ".join(problems)

    def _fetch_pr_raw(
        self, repo: str, number: int, *, config: ResolvedRepoConfig, token: ResolvedToken,
    ) -> dict[str, Any]:
        status, data = self._request(
            "GET", f"{self._repo_path(repo)}/pulls/{number}", config=config, token=token, retries=2,
        )
        if status != 200 or not isinstance(data, dict):
            raise ProtocolError(
                f"Gitea PR #{number} lookup failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status),
                http_status=status,
            )
        return data

    def get_snapshot(
        self, repo: str, number: int, *, config: ResolvedRepoConfig, token: ResolvedToken | None = None,
    ) -> PRSnapshot:
        tok = self._token(config, token)
        pr = self._fetch_pr_raw(repo, number, config=config, token=tok)
        head = pr.get("head") or {}
        head_sha = str(head.get("sha") or "") if isinstance(head, dict) else ""
        merged = bool(pr.get("merged", False))
        pr_state = "closed" if merged or str(pr.get("state") or "open").lower() == "closed" else "open"
        mergeable_raw = pr.get("mergeable")
        mergeable = "" if mergeable_raw is None else ("MERGEABLE" if mergeable_raw else "CONFLICTING")
        reviews = self._all_reviews(repo, number, config=config, token=tok)
        checks_state, _ = self._commit_status(repo, head_sha, config=config, token=tok)
        return PRSnapshot(
            pr_state=pr_state, merged=merged, head_sha=head_sha, mergeable=mergeable,
            review_decision=_derive_gitea_review_decision(reviews), checks_state=checks_state,
            updated_at=str(pr.get("updated_at") or ""), provider="gitea",
            observation=_review_fingerprint_observation(reviews),
        )

    def get_status(
        self, repo: str, number: int, *, config: ResolvedRepoConfig, token: ResolvedToken | None = None,
    ) -> dict[str, Any]:
        tok = self._token(config, token)
        pr = self._fetch_pr_raw(repo, number, config=config, token=tok)
        reviews = self._all_reviews(repo, number, config=config, token=tok)
        head = pr.get("head") or {}
        base = pr.get("base") or {}
        user = pr.get("user") or {}
        state = "MERGED" if pr.get("merged") else str(pr.get("state") or "open").upper()
        mergeable_raw = pr.get("mergeable")
        mergeable = "" if mergeable_raw is None else ("MERGEABLE" if mergeable_raw else "CONFLICTING")
        labels = [str(lbl["name"]) for lbl in pr.get("labels") or [] if isinstance(lbl, dict) and isinstance(lbl.get("name"), str)]
        _, is_wip = strip_wip_title(str(pr.get("title") or ""), config.wip_title_prefixes)
        head_repo = head.get("repo") if isinstance(head, dict) else None
        head_full_name = str(head_repo.get("full_name") or "") if isinstance(head_repo, dict) else ""
        head_sha = str(head.get("sha") or "") if isinstance(head, dict) else ""
        decision, head_approved = _derive_gitea_review_summary(reviews, head_sha)
        return {
            "repo": repo,
            "number": int(pr.get("number", number)),
            "title": str(pr.get("title") or ""),
            "body": str(pr.get("body") or ""),
            "url": str(pr.get("html_url") or ""),
            "state": state,
            "isDraft": bool(pr.get("draft", False)) or is_wip,
            "isCrossRepository": bool(head_full_name and head_full_name.casefold() != repo.casefold()),
            "headRepository": head_full_name,
            "mergeable": mergeable,
            "reviewDecision": decision,
            "reviewers": _normalize_gitea_reviewers(reviews),
            "approval_head_verified": head_approved,
            "approval_stale": bool(decision == "APPROVED" and not head_approved),
            "headRefName": str(head.get("ref") or "") if isinstance(head, dict) else "",
            "baseRefName": str(base.get("ref") or "") if isinstance(base, dict) else "",
            "headRefOid": head_sha,
            "target_sha": str(base.get("sha") or "") if isinstance(base, dict) else "",
            "merge_base_sha": str(pr.get("merge_base") or ""),
            "updatedAt": str(pr.get("updated_at") or ""),
            "author": str(user.get("login") or "") if isinstance(user, dict) else "",
            "labels": labels,
            "provider": "gitea",
            "transport": "direct-gitea",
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
        if limit < 1 or limit > 100:
            raise ProtocolError("limit must be between 1 and 100")
        norm = state.strip().lower()
        api_state = "closed" if norm == "merged" else norm
        if api_state not in {"open", "closed", "all"}:
            raise ProtocolError(f"unsupported state filter: {state!r}")
        tok = self._token(config, token)
        status, batch = self._request(
            "GET",
            f"{self._repo_path(repo)}/pulls?state={api_state}&limit={limit}&sort=recentupdate",
            config=config,
            token=tok,
            retries=2,
        )
        if status != 200 or not isinstance(batch, list):
            raise ProtocolError(
                f"Gitea PR list failed (HTTP {status}): {_error_detail(batch)}",
                transient=is_transient_status(status),
                http_status=status,
            )
        results: list[dict[str, Any]] = []
        for pr in batch:
            if not isinstance(pr, dict):
                continue
            merged = bool(pr.get("merged", False))
            if norm == "merged" and not merged:
                continue
            head = pr.get("head") or {}
            base = pr.get("base") or {}
            user = pr.get("user") or {}
            mergeable_raw = pr.get("mergeable")
            title_text = str(pr.get("title") or "")
            _, is_wip = strip_wip_title(title_text, config.wip_title_prefixes)
            results.append({
                "repo": repo,
                "number": int(pr.get("number") or 0),
                "title": title_text,
                "url": str(pr.get("html_url") or ""),
                "state": "MERGED" if merged else str(pr.get("state") or "open").upper(),
                "isDraft": bool(pr.get("draft", False)) or is_wip,
                "mergeable": "" if mergeable_raw is None else ("MERGEABLE" if mergeable_raw else "CONFLICTING"),
                "reviewDecision": "",
                "headRefName": str(head.get("ref") or "") if isinstance(head, dict) else "",
                "baseRefName": str(base.get("ref") or "") if isinstance(base, dict) else "",
                "headRefOid": str(head.get("sha") or "") if isinstance(head, dict) else "",
                "updatedAt": str(pr.get("updated_at") or ""),
                "author": str(user.get("login") or "") if isinstance(user, dict) else "",
                "provider": "gitea",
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
        tok = self._token(config, token)
        pr = self._fetch_pr_raw(repo, number, config=config, token=tok)
        head_sha = str((pr.get("head") or {}).get("sha") or "")
        state, checks = self._commit_status(repo, head_sha, config=config, token=tok)
        return {
            "repo": repo,
            "number": number,
            "head_sha": head_sha,
            "state": state,
            "checks": checks,
            "provider": "gitea",
        }

    def get_diff(
        self, repo: str, number: int, *, paths: tuple[str, ...] = (),
        config: ResolvedRepoConfig, token: ResolvedToken | None = None,
    ) -> dict[str, Any]:
        return _fetch_gitea_diff(self, repo, number, paths=paths, config=config, token=token)

    def get_file(
        self, repo: str, number: int | None, path: str, *, ref: str = "head",
        start_line: int | None = None, end_line: int | None = None,
        max_bytes: int = 262_144, config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]:
        return _fetch_gitea_file(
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
        tok = self._token(config, token)
        reviews = self._all_reviews(repo, number, config=config, token=tok)
        threads: list[dict[str, Any]] = []
        for review in reviews:
            rid = int(review.get("id") or 0)
            if not rid:
                continue
            status, raw_comments = self._request(
                "GET",
                f"{self._repo_path(repo)}/pulls/{number}/reviews/{rid}/comments",
                config=config,
                token=tok,
                retries=2,
            )
            if status != 200 or not isinstance(raw_comments, list):
                raise ProtocolError(
                    f"Gitea review #{rid} comments failed (HTTP {status}): {_error_detail(raw_comments)}",
                    transient=is_transient_status(status),
                    http_status=status,
                )
            if not raw_comments:
                continue
            comments: list[dict[str, Any]] = []
            all_resolved = True
            file_path = ""
            line_num: int | None = None
            for item in raw_comments:
                if not isinstance(item, dict):
                    continue
                body = str(item.get("body") or "").strip()
                if not body:
                    continue
                user = item.get("user") or {}
                resolver = item.get("resolver")
                if not (isinstance(resolver, dict) and resolver.get("login")):
                    all_resolved = False
                if not file_path:
                    file_path = str(item.get("path") or "")
                if line_num is None and isinstance(item.get("position"), int):
                    line_num = item["position"]
                comments.append({
                    "id": str(item.get("id") or ""),
                    "author": str(user.get("login") or "") if isinstance(user, dict) else "",
                    "body": body,
                    "path": str(item.get("path") or ""),
                    "created_at": str(item.get("created_at") or ""),
                    "updated_at": str(item.get("updated_at") or ""),
                })
            if comments:
                threads.append({
                    "id": str(rid),
                    "is_resolved": all_resolved,
                    "is_outdated": False,
                    "path": file_path,
                    "line": line_num,
                    "comments": comments,
                })
        return {
            "repo": repo,
            "number": number,
            "provider": "gitea",
            "supported": True,
            "threads": threads,
        }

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
        tok = self._token(config, token)
        effective_title = ensure_wip_title(title, config.wip_title_prefixes) if draft else title
        status, data = self._request(
            "POST",
            f"{self._repo_path(repo)}/pulls",
            config=config,
            token=tok,
            json_body={
                "head": head,
                "base": base,
                "title": effective_title,
                "body": body,
            },
        )
        if status not in (200, 201) or not isinstance(data, dict):
            raise ProtocolError(
                f"Gitea PR create failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status),
                http_status=status,
            )
        number = int(data["number"])
        label_error = ""
        if labels:
            try:
                label_error = self._attach_labels(repo, number, labels, config=config, token=tok)
            except ProtocolError as exc:
                label_error = str(exc)
        return {
            "repo": repo,
            "number": number,
            "title": str(data.get("title") or effective_title),
            "url": str(data.get("html_url") or ""),
            "head": head,
            "base": base,
            "head_sha": str((data.get("head") or {}).get("sha") or ""),
            "isDraft": draft,
            "label_error": label_error,
            "provider": "gitea",
        }

    def update_pull(
        self,
        repo: str,
        number: int,
        *,
        title: str | None = None,
        body: str | None = None,
        base: str | None = None,
        expected_content_version: int | None = None,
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
        if expected_content_version is not None:
            if (
                type(expected_content_version) is not int or expected_content_version < 0
                or body is None or title is not None or base is not None
            ):
                raise ProtocolError("Revision-checked updates require a description-only patch")
            patch["content_version"] = expected_content_version
        if not patch:
            raise ProtocolError("update_pull requires at least one of title, body, or base")
        tok = self._token(config, token)
        status, data = self._request(
            "PATCH",
            f"{self._repo_path(repo)}/pulls/{number}",
            config=config,
            token=tok,
            json_body=patch,
        )
        if expected_content_version is not None:
            if status == 409:
                raise ProtocolError("PR description revision changed; no recovery applied", http_status=status)
            if (
                status not in (200, 201) or not isinstance(data, dict)
                or data.get("number") != number or data.get("body") != body
                or type(data.get("content_version")) is not int
                or data["content_version"] != expected_content_version + 1
            ):
                raise ProtocolError(
                    "Recovery write not confirmed; inspect the PR before retrying",
                    http_status=status,
                )
            return {"content_version": expected_content_version + 1}
        if status not in (200, 201) or not isinstance(data, dict):
            raise ProtocolError(
                f"Gitea PR #{number} update failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status),
                http_status=status,
            )
        return {
            "repo": repo,
            "number": number,
            "title": str(data.get("title") or ""),
            "url": str(data.get("html_url") or ""),
            "base": str((data.get("base") or {}).get("ref") or ""),
            "provider": "gitea",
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
        tok = self._token(config, token)
        consent = automerge_label or (config.automerge_label if auto else "")
        if auto and not consent:
            raise ProtocolError(
                f"Gitea auto-merge for {repo}#{number} requires a consent label "
                "(configure pr.automerge_label or pass automerge_label); refusing immediate merge"
            )
        if consent:
            err = self._attach_labels(repo, number, (consent,), config=config, token=tok)
            if err:
                raise ProtocolError(f"Gitea consent label failed for {repo}#{number}: {err}")
            return {
                "repo": repo,
                "number": number,
                "method": norm_method,
                "auto": bool(auto),
                "consent_label": consent,
                "merged": False,
                "provider": "gitea",
            }
        payload: dict[str, Any] = {
            "Do": norm_method,
            "delete_branch_after_merge": bool(delete_branch),
        }
        if expected_head_sha:
            payload["head_commit_id"] = expected_head_sha
        status, data = self._request(
            "POST",
            f"{self._repo_path(repo)}/pulls/{number}/merge",
            config=config,
            token=tok,
            json_body=payload,
        )
        if status not in (200, 201, 204):
            raise ProtocolError(
                f"Gitea PR #{number} merge failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status),
                http_status=status,
            )
        return {
            "repo": repo,
            "number": number,
            "method": norm_method,
            "auto": False,
            "merged": True,
            "branch_deleted": bool(delete_branch),
            "provider": "gitea",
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
        tok = self._token(config, token)
        comment_warning = ""
        if comment.strip():
            try:
                self.post_comment(repo, number, comment, config=config, token=tok)
            except ProtocolError as exc:
                comment_warning = str(exc)
        status, data = self._request(
            "PATCH",
            f"{self._repo_path(repo)}/pulls/{number}",
            config=config,
            token=tok,
            json_body={"state": "closed"},
        )
        if status not in (200, 201):
            raise ProtocolError(
                f"Gitea PR #{number} close failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status),
                http_status=status,
            )
        return {
            "repo": repo,
            "number": number,
            "state": "closed",
            "comment_warning": comment_warning,
            "provider": "gitea",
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
        pr = self._fetch_pr_raw(repo, number, config=config, token=tok)
        title = str(pr.get("title") or "")
        clean, was_wip = strip_wip_title(title, config.wip_title_prefixes)
        if not was_wip:
            raise ProtocolError(f"PR #{number} in {repo} is not in draft state")
        status, data = self._request(
            "PATCH",
            f"{self._repo_path(repo)}/pulls/{number}",
            config=config,
            token=tok,
            json_body={"title": clean},
        )
        if status not in (200, 201):
            raise ProtocolError(
                f"Gitea PR #{number} mark_ready failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status),
                http_status=status,
            )
        return {
            "repo": repo,
            "number": number,
            "title": clean,
            "isDraft": False,
            "provider": "gitea",
        }

    def post_comment(
        self, repo: str, number: int, body: str, *,
        path: str | None = None, line: int | None = None, end_line: int | None = None,
        side: str | None = None, thread_id: str | None = None, commit_sha: str = "",
        config: ResolvedRepoConfig, token: ResolvedToken | None = None, shadow_only: bool = False,
    ) -> dict[str, Any]:
        self._enforce("post_comment", config, call_flag=shadow_only)
        from .protocol_review_writes import build_gitea_review_comment, validate_comment_target
        reject_disallowed_mention(body, what="comment")
        try:
            mode, anchor, _ = validate_comment_target(
                path=path, line=line, end_line=end_line, side=side, thread_id=thread_id,
            )
        except ValueError as exc:
            raise ProtocolError(str(exc)) from None
        if mode == "reply":
            raise ProtocolError("Gitea REST v1 does not support per-thread replies via API")
        if mode == "inline":
            assert anchor is not None
            gitea_comment = build_gitea_review_comment(anchor, body)
            res = self.submit_review(
                repo, number, event="COMMENTED", body="", commit_sha=commit_sha,
                comments=(gitea_comment,), config=config, token=token,
            )
            return {
                "repo": repo, "number": number, "review_id": res["review_id"],
                "path": anchor["path"], "line": anchor["line"], "side": anchor["side"],
                "mode": "inline", "provider": "gitea",
            }
        tok = self._token(config, token)
        status, data = self._request(
            "POST", f"{self._repo_path(repo)}/issues/{number}/comments",
            config=config, token=tok, json_body={"body": body},
        )
        if status not in (200, 201) or not isinstance(data, dict):
            raise ProtocolError(
                f"Gitea comment failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status), http_status=status,
            )
        return {
            "repo": repo, "number": number, "comment_id": str(data.get("id") or ""),
            "url": str(data.get("html_url") or ""), "provider": "gitea",
        }

    def submit_review(
        self, repo: str, number: int, *, event: str, body: str = "", commit_sha: str = "",
        comments: tuple[dict[str, Any], ...] = (), config: ResolvedRepoConfig,
        token: ResolvedToken | None = None, shadow_only: bool = False,
    ) -> dict[str, Any]:
        self._enforce("submit_review", config, call_flag=shadow_only)
        from .protocol_review_writes import normalize_gitea_review_comments
        canonical = normalize_review_event(event)
        if body:
            reject_disallowed_mention(body, what="review")
        normalized_comments = normalize_gitea_review_comments(comments) if comments else []
        tok = self._token(config, token)
        payload: dict[str, Any] = {"event": _GITEA_REVIEW_EVENT[canonical], "body": body}
        if commit_sha:
            payload["commit_id"] = commit_sha
        if normalized_comments:
            payload["comments"] = normalized_comments
        status, data = self._request(
            "POST", f"{self._repo_path(repo)}/pulls/{number}/reviews",
            config=config, token=tok, json_body=payload,
        )
        if status not in (200, 201) or not isinstance(data, dict):
            raise ProtocolError(
                f"Gitea review submission failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status), http_status=status,
            )
        return {"repo": repo, "number": number, "review_id": str(data.get("id") or ""), "state": canonical, "provider": "gitea"}

    def set_thread_resolved(
        self, repo: str, number: int, thread_id: str, *, resolved: bool,
        resolution_status: str | None = None, config: ResolvedRepoConfig, token: ResolvedToken | None = None,
    ) -> dict[str, Any]:
        self._enforce("set_thread_resolved", config)
        _ = (repo, number, thread_id, resolved, resolution_status, config, token)
        raise ProtocolError("Gitea REST v1 does not support per-thread resolution via API")

    def request_review(
        self, repo: str, number: int, *, reviewer: str = "",
        config: ResolvedRepoConfig, token: ResolvedToken | None = None,
    ) -> dict[str, Any]:
        self._enforce("request_review", config)
        chosen = normalize_reviewer_login(reviewer or config.reviewer)
        if not chosen:
            return no_reviewer_payload(repo, number, "gitea")
        tok = self._token(config, token)
        head = (self._fetch_pr_raw(repo, number, config=config, token=tok)).get("head") or {}
        head_sha = str(head.get("sha") or "").strip() if isinstance(head, dict) else ""
        if head_sha:
            refusal = gitea_duplicate_review_refusal(
                self._all_reviews(repo, number, config=config, token=tok),
                repo=repo, number=number, head_sha=head_sha, reviewer=chosen,
            )
            if refusal is not None:
                return refusal
        status, data = self._request(
            "POST", f"{self._repo_path(repo)}/pulls/{number}/requested_reviewers",
            config=config, token=tok, json_body={"reviewers": [chosen]},
        )
        if status not in (200, 201):
            raise ProtocolError(
                f"Gitea review request failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status), http_status=status,
            )
        return requested_review_payload(repo, number, chosen, "gitea")


__all__ = ["GiteaProtocolDriver"]
