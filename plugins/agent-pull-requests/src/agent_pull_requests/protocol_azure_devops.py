"""Standalone in-process Azure DevOps REST 7.1 protocol driver.

Speaks directly to Azure DevOps Git Pull Requests REST APIs using PAT Basic auth
or AAD Bearer auth without delegating PR operations to ``agent-worktrees``.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from .github_contract import parse_repo_slug
from .protocol_azure_devops_helpers import (
    ado_error_detail as _error_detail,
)
from .protocol_azure_devops_helpers import (
    derive_ado_checks_state as _derive_ado_checks_state,
)
from .protocol_azure_devops_helpers import (
    derive_ado_review_decision as _derive_ado_review_decision,
)
from .protocol_azure_devops_helpers import (
    fetch_policy_evaluations as _fetch_policy_evaluations,
)
from .protocol_azure_devops_helpers import (
    normalize_branch_ref as _normalize_branch_ref,
)
from .protocol_azure_devops_helpers import (
    votes_observation as _votes_observation,
)
from .protocol_base import (
    ADO_VERDICT_VOTE_CODES,
    ProtocolError,
    ResolvedToken,
    basic_pat_auth_header,
    bearer_auth_header,
    enforce_ado_mutation_allowed,
    http_json_request,
    is_transient_status,
    normalize_review_event,
    reject_disallowed_mention,
    resolve_driver_token,
)
from .repo_config import Protocol, ResolvedRepoConfig, _validate_api_base
from .watch_contract import PRSnapshot

_API_VERSION = "api-version=7.1"
_MERGE_STRATEGIES = {
    "squash": "squash",
    "merge": "noFastForward",
    "rebase": "rebase",
}
_ADO_VOTE_MAP = {
    "APPROVED": 10,
    "CHANGES_REQUESTED": -5,
    "COMMENTED": 0,
}


class AzureDevOpsProtocolDriver:
    """In-process standalone Azure DevOps REST 7.1 pull-request protocol driver."""

    protocol: Protocol = "azure-devops"

    def __init__(self, *, shadow_only: bool = False) -> None:
        if type(shadow_only) is not bool:
            raise ValueError("shadow_only must be a boolean")
        self.shadow_only = shadow_only

    def _org_base(self, config: ResolvedRepoConfig) -> str:
        base = _validate_api_base(config.api_base) if config.api_base else ""
        if not base:
            raise ProtocolError(
                f"Azure DevOps driver requires org api_base for {config.repo} "
                "(e.g. https://dev.azure.com/<org>)"
            )
        return base

    def _pr_base(self, config: ResolvedRepoConfig, repo: str) -> str:
        project, name = parse_repo_slug(repo)
        org = self._org_base(config)
        return (
            f"{org}/{quote(project, safe='')}/_apis/git/repositories/"
            f"{quote(name, safe='')}/pullRequests"
        )

    def _web_url(self, config: ResolvedRepoConfig, repo: str, number: int) -> str:
        project, name = parse_repo_slug(repo)
        org = self._org_base(config)
        return f"{org}/{quote(project, safe='')}/_git/{quote(name, safe='')}/pullrequest/{number}"

    def _headers(self, token: ResolvedToken) -> dict[str, str]:
        auth = (
            bearer_auth_header(token.value)
            if token.auth_kind == "bearer"
            else basic_pat_auth_header(token.value)
        )
        return {
            "Authorization": auth,
            "Accept": "application/json",
            "X-TFS-FedAuthRedirect": "Suppress",
        }

    def _token(self, config: ResolvedRepoConfig, token: ResolvedToken | None) -> ResolvedToken:
        return token if token is not None else resolve_driver_token(config)

    def resolve_token(
        self, config: ResolvedRepoConfig, *, token: ResolvedToken | None = None,
    ) -> ResolvedToken:
        return self._token(config, token)

    def _request(
        self,
        method: str,
        url: str,
        *,
        token: ResolvedToken,
        json_body: Any | None = None,
    ) -> tuple[int, Any]:
        status, payload, resp_headers = http_json_request(
            method, url, headers=self._headers(token), json_body=json_body,
        )
        content_type = str(resp_headers.get("content-type") or "").split(";", 1)[0].strip().lower()
        if status == 203 or (200 <= status < 300 and content_type == "text/html"):
            raise ProtocolError(
                f"Azure DevOps returned a sign-in page instead of JSON (HTTP {status}); "
                "credentials were not accepted — re-authenticate or refresh token",
                transient=False,
                http_status=status,
            )
        return status, payload

    def _verify_repo_target(self, data: dict[str, Any], repo: str) -> None:
        project, name = parse_repo_slug(repo)
        repo_obj = data.get("repository")
        if not isinstance(repo_obj, dict):
            return
        actual_repo = str(repo_obj.get("name") or "")
        actual_repo_id = str(repo_obj.get("id") or "")
        proj_obj = repo_obj.get("project")
        actual_proj = str(proj_obj.get("name") or "") if isinstance(proj_obj, dict) else ""
        actual_proj_id = str(proj_obj.get("id") or "") if isinstance(proj_obj, dict) else ""
        repo_candidates = {c.casefold() for c in (actual_repo, actual_repo_id) if c}
        if repo_candidates and name.casefold() not in repo_candidates:
            raise ProtocolError(
                f"Azure DevOps PR repository mismatch: expected {repo!r}, got {actual_proj}/{actual_repo}"
            )
        proj_candidates = {c.casefold() for c in (actual_proj, actual_proj_id) if c}
        if proj_candidates and project.casefold() not in proj_candidates:
            raise ProtocolError(
                f"Azure DevOps PR project mismatch: expected {repo!r}, got {actual_proj}/{actual_repo}"
            )

    def _fetch_pr_raw(
        self, repo: str, number: int, *, config: ResolvedRepoConfig, token: ResolvedToken,
    ) -> dict[str, Any]:
        url = f"{self._pr_base(config, repo)}/{number}?{_API_VERSION}"
        status, data = self._request("GET", url, token=token)
        if status != 200 or not isinstance(data, dict):
            raise ProtocolError(
                f"Azure DevOps PR #{number} lookup failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status),
                http_status=status,
            )
        self._verify_repo_target(data, repo)
        return data

    def _latest_iteration_id(
        self, repo: str, number: int, *, config: ResolvedRepoConfig, token: ResolvedToken,
    ) -> int | None:
        url = f"{self._pr_base(config, repo)}/{number}/iterations?{_API_VERSION}"
        status, data = self._request("GET", url, token=token)
        if status == 404:
            return None
        if status != 200 or not isinstance(data, dict):
            raise ProtocolError(
                f"Azure DevOps PR #{number} iterations failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status),
                http_status=status,
            )
        ids = [
            item["id"]
            for item in (data.get("value") or [])
            if isinstance(item, dict) and type(item.get("id")) is int and item["id"] > 0
        ]
        return max(ids) if ids else None

    def _fetch_statuses(
        self, repo: str, number: int, *, config: ResolvedRepoConfig, token: ResolvedToken,
    ) -> list[Any]:
        url = f"{self._pr_base(config, repo)}/{number}/statuses?{_API_VERSION}"
        status, data = self._request("GET", url, token=token)
        if status == 404:
            return []
        if status != 200 or not isinstance(data, dict):
            raise ProtocolError(
                f"Azure DevOps PR #{number} statuses failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status),
                http_status=status,
            )
        items = data.get("value")
        return items if isinstance(items, list) else []

    def _authenticated_user_id(self, config: ResolvedRepoConfig, token: ResolvedToken) -> str:
        url = f"{self._org_base(config)}/_apis/connectionData"
        status, data = self._request("GET", url, token=token)
        if status != 200 or not isinstance(data, dict):
            raise ProtocolError(
                f"Azure DevOps connectionData lookup failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status),
                http_status=status,
            )
        user = data.get("authenticatedUser")
        uid = str(user.get("id") or "") if isinstance(user, dict) else ""
        if not uid:
            raise ProtocolError("Azure DevOps connectionData did not include authenticatedUser.id")
        return uid

    def get_snapshot(
        self,
        repo: str,
        number: int,
        *,
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> PRSnapshot:
        tok = self._token(config, token)
        pr = self._fetch_pr_raw(repo, number, config=config, token=tok)
        raw_status = str(pr.get("status") or "active").lower()
        merged = raw_status == "completed"
        pr_state = "closed" if raw_status in {"completed", "abandoned"} else "open"
        ms = str(pr.get("mergeStatus") or "").lower()
        if ms == "succeeded":
            mergeable = "MERGEABLE"
        elif ms in {"", "queued", "notset"}:
            mergeable = ""
        else:
            mergeable = "CONFLICTING"
        head_commit = pr.get("lastMergeSourceCommit") or {}
        head_sha = str(head_commit.get("commitId") or "") if isinstance(head_commit, dict) else ""
        raw_reviewers = pr.get("reviewers")
        reviewers: list[Any] = raw_reviewers if isinstance(raw_reviewers, list) else []
        statuses = self._fetch_statuses(repo, number, config=config, token=tok)
        has_iter_scoped = any(
            isinstance(s, dict) and isinstance(s.get("iterationId"), int) and s["iterationId"] > 0
            for s in statuses
        )
        latest_iter = (
            self._latest_iteration_id(repo, number, config=config, token=tok)
            if has_iter_scoped
            else None
        )
        checks_state, _ = _derive_ado_checks_state(statuses, latest_iteration_id=latest_iter)
        return PRSnapshot(
            pr_state=pr_state,
            merged=merged,
            head_sha=head_sha,
            mergeable=mergeable,
            review_decision=_derive_ado_review_decision(reviewers),
            checks_state=checks_state,
            updated_at=str(pr.get("closedDate") or pr.get("creationDate") or ""),
            provider="azure-devops",
            observation=_votes_observation(reviewers),
        )

    def get_status(
        self,
        repo: str,
        number: int,
        *,
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]:
        tok = self._token(config, token)
        pr = self._fetch_pr_raw(repo, number, config=config, token=tok)
        raw_status = str(pr.get("status") or "active").lower()
        state = "MERGED" if raw_status == "completed" else ("CLOSED" if raw_status == "abandoned" else "OPEN")
        ms = str(pr.get("mergeStatus") or "").lower()
        mergeable = "MERGEABLE" if ms == "succeeded" else ("" if ms in {"", "queued", "notset"} else "CONFLICTING")
        raw_reviewers = pr.get("reviewers")
        reviewers: list[Any] = raw_reviewers if isinstance(raw_reviewers, list) else []
        created_by = pr.get("createdBy") or {}
        head_commit = pr.get("lastMergeSourceCommit") or {}
        repo_obj = pr.get("repository") or {}
        proj_obj = repo_obj.get("project") if isinstance(repo_obj, dict) else {}
        project_id = str(proj_obj.get("id") or "") if isinstance(proj_obj, dict) else ""
        labels = [
            str(lbl["name"])
            for lbl in pr.get("labels") or []
            if isinstance(lbl, dict) and isinstance(lbl.get("name"), str)
        ]
        if pr.get("autoCompleteSetBy"):
            labels.append("auto-complete")
        return {
            "repo": repo,
            "number": int(pr.get("pullRequestId", number)),
            "title": str(pr.get("title") or ""),
            "body": str(pr.get("description") or ""),
            "url": self._web_url(config, repo, number),
            "state": state,
            "isDraft": bool(pr.get("isDraft", False)),
            "mergeable": mergeable,
            "reviewDecision": _derive_ado_review_decision(reviewers),
            "headRefName": str(pr.get("sourceRefName") or "").removeprefix("refs/heads/"),
            "baseRefName": str(pr.get("targetRefName") or "").removeprefix("refs/heads/"),
            "headRefOid": str(head_commit.get("commitId") or "") if isinstance(head_commit, dict) else "",
            "projectId": project_id,
            "updatedAt": str(pr.get("closedDate") or pr.get("creationDate") or ""),
            "author": (
                str(created_by.get("displayName") or created_by.get("uniqueName") or "")
                if isinstance(created_by, dict)
                else ""
            ),
            "labels": labels,
            "autoComplete": bool(pr.get("autoCompleteSetBy")),
            "provider": "azure-devops",
            "transport": "direct-azure-devops",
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
        state_map = {
            "open": "active",
            "closed": "abandoned",
            "merged": "completed",
            "all": "all",
        }
        ado_status = state_map.get(state.strip().lower())
        if ado_status is None:
            raise ProtocolError(f"unsupported state filter: {state!r}")
        tok = self._token(config, token)
        url = (
            f"{self._pr_base(config, repo)}?searchCriteria.status={ado_status}"
            f"&$top={limit}&{_API_VERSION}"
        )
        status, data = self._request("GET", url, token=tok)
        if status != 200 or not isinstance(data, dict):
            raise ProtocolError(
                f"Azure DevOps PR list failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status),
                http_status=status,
            )
        results: list[dict[str, Any]] = []
        for pr in data.get("value") or []:
            if not isinstance(pr, dict):
                continue
            num = int(pr.get("pullRequestId") or 0)
            raw_status = str(pr.get("status") or "active").lower()
            st = "MERGED" if raw_status == "completed" else ("CLOSED" if raw_status == "abandoned" else "OPEN")
            created_by = pr.get("createdBy") or {}
            head_commit = pr.get("lastMergeSourceCommit") or {}
            raw_reviewers = pr.get("reviewers")
            reviewers: list[Any] = raw_reviewers if isinstance(raw_reviewers, list) else []
            results.append({
                "repo": repo,
                "number": num,
                "title": str(pr.get("title") or ""),
                "url": self._web_url(config, repo, num),
                "state": st,
                "isDraft": bool(pr.get("isDraft", False)),
                "mergeable": "",
                "reviewDecision": _derive_ado_review_decision(reviewers),
                "headRefName": str(pr.get("sourceRefName") or "").removeprefix("refs/heads/"),
                "baseRefName": str(pr.get("targetRefName") or "").removeprefix("refs/heads/"),
                "headRefOid": str(head_commit.get("commitId") or "") if isinstance(head_commit, dict) else "",
                "updatedAt": str(pr.get("closedDate") or pr.get("creationDate") or ""),
                "author": (
                    str(created_by.get("displayName") or created_by.get("uniqueName") or "")
                    if isinstance(created_by, dict)
                    else ""
                ),
                "provider": "azure-devops",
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
        head_commit = pr.get("lastMergeSourceCommit") or {}
        head_sha = str(head_commit.get("commitId") or "") if isinstance(head_commit, dict) else ""
        statuses = self._fetch_statuses(repo, number, config=config, token=tok)
        has_iter_scoped = any(
            isinstance(s, dict) and isinstance(s.get("iterationId"), int) and s["iterationId"] > 0
            for s in statuses
        )
        latest_iter = (
            self._latest_iteration_id(repo, number, config=config, token=tok)
            if has_iter_scoped
            else None
        )
        state, checks = _derive_ado_checks_state(statuses, latest_iteration_id=latest_iter)
        return {
            "repo": repo,
            "number": number,
            "head_sha": head_sha,
            "state": state,
            "checks": checks,
            "provider": "azure-devops",
        }

    def get_policy_evaluations(
        self, repo: str, number: int, *, project_id: str = "",
        config: ResolvedRepoConfig, token: ResolvedToken | None = None,
    ) -> dict[str, Any]:
        return _fetch_policy_evaluations(
            self, repo, number, project_id=project_id, config=config, token=token,
        )

    def get_diff(
        self,
        repo: str,
        number: int,
        *,
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]:
        tok = self._token(config, token)
        iters_url = f"{self._pr_base(config, repo)}/{number}/iterations?{_API_VERSION}"
        status, iters_data = self._request("GET", iters_url, token=tok)
        if status != 200 or not isinstance(iters_data, dict):
            raise ProtocolError(
                f"Azure DevOps PR #{number} iterations failed (HTTP {status}): {_error_detail(iters_data)}",
                transient=is_transient_status(status),
                http_status=status,
            )
        iterations = iters_data.get("value") or []
        if not iterations:
            return {
                "repo": repo,
                "number": number,
                "provider": "azure-devops",
                "supported": True,
                "diff": "",
                "changed_files": [],
            }
        latest_id = int(iterations[-1].get("id") or 1)
        changed_files: list[dict[str, str]] = []
        skip = 0
        top = 100
        truncated = False
        max_pages = 20
        for page in range(max_pages):
            changes_url = (
                f"{self._pr_base(config, repo)}/{number}/iterations/{latest_id}/changes"
                f"?{_API_VERSION}&$top={top}&$skip={skip}"
            )
            c_status, c_data = self._request("GET", changes_url, token=tok)
            if c_status != 200 or not isinstance(c_data, dict):
                raise ProtocolError(
                    f"Azure DevOps PR #{number} changes failed (HTTP {c_status}): {_error_detail(c_data)}",
                    transient=is_transient_status(c_status),
                    http_status=c_status,
                )
            for entry in c_data.get("changeEntries") or []:
                if not isinstance(entry, dict):
                    continue
                item = entry.get("item") or {}
                path = str(item.get("path") or "") if isinstance(item, dict) else ""
                if path:
                    changed_files.append({
                        "path": path,
                        "change_type": str(entry.get("changeType") or ""),
                    })
            raw_next_skip = c_data.get("nextSkip")
            raw_next_top = c_data.get("nextTop")
            if isinstance(raw_next_skip, int) and raw_next_skip > skip:
                if page + 1 >= max_pages:
                    truncated = True
                    break
                skip = raw_next_skip
                if isinstance(raw_next_top, int) and raw_next_top > 0:
                    top = raw_next_top
                continue
            break
        return {
            "repo": repo,
            "number": number,
            "provider": "azure-devops",
            "supported": False,
            "error": "Azure DevOps REST API exposes changed file entries rather than raw unified diff",
            "diff": "",
            "changed_files": changed_files,
            "truncated": truncated,
        }

    def get_threads(
        self,
        repo: str,
        number: int,
        *,
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]:
        tok = self._token(config, token)
        url = f"{self._pr_base(config, repo)}/{number}/threads?{_API_VERSION}"
        status, data = self._request("GET", url, token=tok)
        if status != 200 or not isinstance(data, dict):
            raise ProtocolError(
                f"Azure DevOps PR #{number} threads failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status),
                http_status=status,
            )
        threads: list[dict[str, Any]] = []
        for item in data.get("value") or []:
            if not isinstance(item, dict) or item.get("isDeleted"):
                continue
            comments: list[dict[str, Any]] = []
            for c in item.get("comments") or []:
                if not isinstance(c, dict) or c.get("isDeleted"):
                    continue
                ctype = c.get("commentType")
                if ctype == 3 or str(ctype).lower() == "system":
                    continue
                text = str(c.get("content") or "").strip()
                if not text:
                    continue
                author = c.get("author") or {}
                comments.append({
                    "id": str(c.get("id") or ""),
                    "author": str(author.get("displayName") or author.get("uniqueName") or "") if isinstance(author, dict) else "",
                    "body": text,
                    "created_at": str(c.get("publishedDate") or ""),
                    "updated_at": str(c.get("lastUpdatedDate") or ""),
                })
            if not comments:
                continue
            ctx = item.get("threadContext") or {}
            thread_status = str(item.get("status") or "").lower()
            line_num = None
            if isinstance(ctx, dict):
                right = ctx.get("rightFileStart") or {}
                if isinstance(right, dict) and isinstance(right.get("line"), int):
                    line_num = right["line"]
            threads.append({
                "id": str(item.get("id") or ""),
                "status": thread_status,
                "is_resolved": thread_status in {"fixed", "closed", "wontfix", "bydesign"},
                "is_outdated": False,
                "path": str(ctx.get("filePath") or "") if isinstance(ctx, dict) else "",
                "line": line_num,
                "comments": comments,
            })
        return {
            "repo": repo,
            "number": number,
            "provider": "azure-devops",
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
        enforce_ado_mutation_allowed("create_pull", shadow_only=self.shadow_only)
        reject_disallowed_mention(title, what="PR title")
        reject_disallowed_mention(body, what="PR description")
        tok = self._token(config, token)
        url = f"{self._pr_base(config, repo)}?{_API_VERSION}"
        payload: dict[str, Any] = {
            "sourceRefName": _normalize_branch_ref(head),
            "targetRefName": _normalize_branch_ref(base),
            "title": title,
            "description": body,
            "isDraft": bool(draft),
        }
        status, data = self._request("POST", url, token=tok, json_body=payload)
        if status not in (200, 201) or not isinstance(data, dict):
            raise ProtocolError(
                f"Azure DevOps PR create failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status),
                http_status=status,
            )
        number = int(data["pullRequestId"])
        label_errors: list[str] = []
        for lbl in labels:
            if not lbl:
                continue
            l_status, l_data = self._request(
                "POST",
                f"{self._pr_base(config, repo)}/{number}/labels?{_API_VERSION}",
                token=tok,
                json_body={"name": lbl},
            )
            if l_status not in (200, 201):
                label_errors.append(f"{lbl}: HTTP {l_status} ({_error_detail(l_data)})")
        head_commit = data.get("lastMergeSourceCommit") or {}
        return {
            "repo": repo,
            "number": number,
            "title": str(data.get("title") or title),
            "url": self._web_url(config, repo, number),
            "head": head,
            "base": base,
            "head_sha": str(head_commit.get("commitId") or "") if isinstance(head_commit, dict) else "",
            "isDraft": bool(data.get("isDraft", draft)),
            "label_error": "; ".join(label_errors),
            "provider": "azure-devops",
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
        enforce_ado_mutation_allowed("update_pull", shadow_only=self.shadow_only)
        patch: dict[str, Any] = {}
        if title is not None:
            reject_disallowed_mention(title, what="PR title")
            patch["title"] = title
        if body is not None:
            reject_disallowed_mention(body, what="PR description")
            patch["description"] = body
        if base is not None:
            patch["targetRefName"] = _normalize_branch_ref(base)
        if not patch:
            raise ProtocolError("update_pull requires at least one of title, body, or base")
        tok = self._token(config, token)
        url = f"{self._pr_base(config, repo)}/{number}?{_API_VERSION}"
        status, data = self._request("PATCH", url, token=tok, json_body=patch)
        if status != 200 or not isinstance(data, dict):
            raise ProtocolError(
                f"Azure DevOps PR #{number} update failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status),
                http_status=status,
            )
        return {
            "repo": repo,
            "number": number,
            "title": str(data.get("title") or ""),
            "url": self._web_url(config, repo, number),
            "base": str(data.get("targetRefName") or "").removeprefix("refs/heads/"),
            "provider": "azure-devops",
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
        enforce_ado_mutation_allowed("merge_pull", shadow_only=self.shadow_only)
        _ = automerge_label
        strategy = _MERGE_STRATEGIES.get(method.strip().lower())
        if strategy is None:
            raise ProtocolError(f"unsupported merge method {method!r}")
        tok = self._token(config, token)
        completion_options: dict[str, Any] = {
            "mergeStrategy": strategy,
            "deleteSourceBranch": bool(delete_branch),
        }
        patch: dict[str, Any] = {"completionOptions": completion_options}
        live_head_sha = ""
        if expected_head_sha.strip() or bypass_policy or not auto:
            pr = self._fetch_pr_raw(repo, number, config=config, token=tok)
            head_commit = pr.get("lastMergeSourceCommit") or {}
            live_head_sha = str(head_commit.get("commitId") or "") if isinstance(head_commit, dict) else ""
            if expected_head_sha.strip() and (
                not live_head_sha or live_head_sha.casefold() != expected_head_sha.strip().casefold()
            ):
                raise ProtocolError(
                    f"Azure DevOps PR #{number} head moved: expected {expected_head_sha.strip()!r}, "
                    f"observed {live_head_sha!r}; refusing merge/auto-complete"
                )
        if bypass_policy or not auto:
            head_sha = expected_head_sha.strip() or live_head_sha
            if not head_sha:
                raise ProtocolError(f"could not determine lastMergeSourceCommit for {repo}#{number}")
            if bypass_policy:
                completion_options["bypassPolicy"] = True
                if bypass_reason:
                    completion_options["bypassReason"] = bypass_reason
            patch["status"] = "completed"
            patch["lastMergeSourceCommit"] = {"commitId": head_sha}
        else:
            uid = self._authenticated_user_id(config, tok)
            patch["autoCompleteSetBy"] = {"id": uid}
        url = f"{self._pr_base(config, repo)}/{number}?{_API_VERSION}"
        status, data = self._request("PATCH", url, token=tok, json_body=patch)
        if status != 200 or not isinstance(data, dict):
            raise ProtocolError(
                f"Azure DevOps PR #{number} merge/auto-complete failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status),
                http_status=status,
            )
        merged = str(data.get("status") or "").lower() == "completed"
        return {
            "repo": repo,
            "number": number,
            "method": method.strip().lower(),
            "auto": bool(auto and not bypass_policy),
            "merged": merged,
            "provider": "azure-devops",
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
        enforce_ado_mutation_allowed("close_pull", shadow_only=self.shadow_only)
        tok = self._token(config, token)
        comment_warning = ""
        if comment.strip():
            try:
                self.post_comment(repo, number, comment, config=config, token=tok)
            except ProtocolError as exc:
                comment_warning = str(exc)
        url = f"{self._pr_base(config, repo)}/{number}?{_API_VERSION}"
        status, data = self._request("PATCH", url, token=tok, json_body={"status": "abandoned"})
        if status != 200:
            raise ProtocolError(
                f"Azure DevOps PR #{number} abandon failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status),
                http_status=status,
            )
        return {
            "repo": repo,
            "number": number,
            "state": "closed",
            "comment_warning": comment_warning,
            "provider": "azure-devops",
        }

    def mark_ready(
        self,
        repo: str,
        number: int,
        *,
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]:
        enforce_ado_mutation_allowed("mark_ready", shadow_only=self.shadow_only)
        tok = self._token(config, token)
        pr = self._fetch_pr_raw(repo, number, config=config, token=tok)
        if not pr.get("isDraft"):
            raise ProtocolError(f"PR #{number} in {repo} is not in draft state")
        url = f"{self._pr_base(config, repo)}/{number}?{_API_VERSION}"
        status, data = self._request("PATCH", url, token=tok, json_body={"isDraft": False})
        if status != 200:
            raise ProtocolError(
                f"Azure DevOps PR #{number} mark_ready failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status),
                http_status=status,
            )
        return {"repo": repo, "number": number, "isDraft": False, "provider": "azure-devops"}

    def post_comment(
        self,
        repo: str,
        number: int,
        body: str,
        *,
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
        shadow_only: bool = False,
    ) -> dict[str, Any]:
        enforce_ado_mutation_allowed("post_comment", shadow_only=self.shadow_only or shadow_only)
        reject_disallowed_mention(body, what="comment")
        tok = self._token(config, token)
        url = f"{self._pr_base(config, repo)}/{number}/threads?{_API_VERSION}"
        status, data = self._request(
            "POST",
            url,
            token=tok,
            json_body={
                "comments": [{"parentCommentId": 0, "content": body, "commentType": 1}],
                "status": "active",
            },
        )
        if status not in (200, 201) or not isinstance(data, dict):
            raise ProtocolError(
                f"Azure DevOps comment failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status),
                http_status=status,
            )
        return {
            "repo": repo,
            "number": number,
            "thread_id": str(data.get("id") or ""),
            "provider": "azure-devops",
        }

    def submit_review(
        self,
        repo: str,
        number: int,
        *,
        event: str,
        body: str = "",
        commit_sha: str = "",
        comments: tuple[dict[str, Any], ...] = (),
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
        shadow_only: bool = False,
    ) -> dict[str, Any]:
        raw_vote = ADO_VERDICT_VOTE_CODES.get(event.strip().upper()) if isinstance(event, str) else None
        enforce_ado_mutation_allowed(
            "submit_review", shadow_only=self.shadow_only or shadow_only, vote=raw_vote,
        )
        canonical = normalize_review_event(event)
        if body:
            reject_disallowed_mention(body, what="review")
        validated_inline: list[tuple[str, int, str]] = []
        for item in comments:
            text = str(item.get("body") or "").strip()
            path = str(item.get("path") or "").strip()
            raw_line = item.get("line")
            if not text:
                raise ProtocolError("Azure DevOps inline review comment requires non-empty body")
            reject_disallowed_mention(text, what="review comment")
            if not path or type(raw_line) is not int or raw_line < 1:
                raise ProtocolError(
                    "Azure DevOps inline review comment requires non-empty path and positive integer line"
                )
            norm_path = path if path.startswith("/") else f"/{path}"
            validated_inline.append((norm_path, raw_line, text))
        if canonical == "COMMENTED" and not body.strip() and not validated_inline:
            raise ProtocolError("COMMENTED review requires a non-empty body or inline comments")

        tok = self._token(config, token)
        if commit_sha.strip():
            pr = self._fetch_pr_raw(repo, number, config=config, token=tok)
            head_commit = pr.get("lastMergeSourceCommit") or {}
            live_sha = str(head_commit.get("commitId") or "") if isinstance(head_commit, dict) else ""
            if not live_sha or live_sha.casefold() != commit_sha.strip().casefold():
                raise ProtocolError(
                    f"Azure DevOps PR #{number} head moved: expected commit {commit_sha.strip()!r}, "
                    f"observed {live_sha!r}; refusing review submission"
                )

        # Publish inline review threads before/with the verdict so feedback is never silently dropped.
        inline_thread_ids: list[str] = []
        for norm_path, line_num, text in validated_inline:
            t_url = f"{self._pr_base(config, repo)}/{number}/threads?{_API_VERSION}"
            t_status, t_data = self._request(
                "POST",
                t_url,
                token=tok,
                json_body={
                    "comments": [{"parentCommentId": 0, "content": text, "commentType": 1}],
                    "status": "active",
                    "threadContext": {
                        "filePath": norm_path,
                        "rightFileStart": {"line": line_num, "offset": 1},
                        "rightFileEnd": {"line": line_num, "offset": 1},
                    },
                },
            )
            if t_status not in (200, 201) or not isinstance(t_data, dict):
                raise ProtocolError(
                    f"Azure DevOps inline review thread failed (HTTP {t_status}): {_error_detail(t_data)}",
                    transient=is_transient_status(t_status),
                    http_status=t_status,
                )
            inline_thread_ids.append(str(t_data.get("id") or ""))

        if body.strip():
            self.post_comment(repo, number, body, config=config, token=tok)

        # COMMENTED must never PUT vote=0, which would erase an existing approval/rejection vote.
        if canonical == "COMMENTED":
            return {
                "repo": repo,
                "number": number,
                "reviewer_id": "",
                "vote": None,
                "state": canonical,
                "inline_thread_ids": inline_thread_ids,
                "provider": "azure-devops",
            }

        uid = self._authenticated_user_id(config, tok)
        vote = _ADO_VOTE_MAP[canonical]
        url = f"{self._pr_base(config, repo)}/{number}/reviewers/{quote(uid, safe='')}?{_API_VERSION}"
        status, data = self._request("PUT", url, token=tok, json_body={"vote": vote})
        if status not in (200, 201):
            raise ProtocolError(
                f"Azure DevOps vote submission failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status),
                http_status=status,
            )
        return {
            "repo": repo,
            "number": number,
            "reviewer_id": uid,
            "vote": vote,
            "state": canonical,
            "inline_thread_ids": inline_thread_ids,
            "provider": "azure-devops",
        }

    def set_thread_resolved(
        self,
        repo: str,
        number: int,
        thread_id: str,
        *,
        resolved: bool,
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]:
        enforce_ado_mutation_allowed("set_thread_resolved", shadow_only=self.shadow_only)
        tid = thread_id.strip()
        if not tid or not tid.isdigit():
            raise ProtocolError(f"Azure DevOps thread_id must be a numeric id, got {thread_id!r}")
        tok = self._token(config, token)
        target_status = "fixed" if resolved else "active"
        url = f"{self._pr_base(config, repo)}/{number}/threads/{tid}?{_API_VERSION}"
        status, data = self._request("PATCH", url, token=tok, json_body={"status": target_status})
        if status != 200:
            raise ProtocolError(
                f"Azure DevOps thread #{tid} update failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status),
                http_status=status,
            )
        return {
            "repo": repo,
            "number": number,
            "thread_id": tid,
            "status": target_status,
            "is_resolved": resolved,
            "provider": "azure-devops",
        }

    def request_review(
        self,
        repo: str,
        number: int,
        *,
        reviewer: str = "",
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]:
        _ = token
        return {
            "repo": repo,
            "number": number,
            "supported": False,
            "requested": False,
            "reviewer": (reviewer or config.reviewer).strip(),
            "detail": "Azure DevOps has no automated bot review-request binding",
            "provider": "azure-devops",
        }


__all__ = ["AzureDevOpsProtocolDriver"]
