"""Standalone in-process Azure DevOps REST 7.1 protocol driver.

Speaks directly to Azure DevOps Git Pull Requests REST APIs using PAT Basic auth
or AAD Bearer auth without delegating PR operations to ``agent-worktrees``.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from .github_contract import parse_repo_slug
from .protocol_azure_devops_diff import (
    fetch_ado_diff as _fetch_ado_diff,
    fetch_ado_file as _fetch_ado_file,
    fetch_ado_pr_lineage as _fetch_ado_pr_lineage,
)
from .protocol_azure_devops_helpers import (
    ado_error_detail as _error_detail,
    combine_ado_checks_and_policy_state as _combine_ado_checks_and_policy_state,
)
from .protocol_threads_helpers import (
    extract_ado_threads as _extract_ado_threads,
    normalize_ado_reviewers as _normalize_ado_reviewers,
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
    ProtocolError,
    ResolvedToken,
    basic_pat_auth_header,
    bearer_auth_header,
    enforce_ado_mutation_allowed,
    http_json_request,
    is_transient_status,
    reject_disallowed_mention,
    resolve_driver_token,
)
from .protocol_review_writes import (
    build_ado_thread_context,
    lookup_ado_vote_code,
    normalize_ado_review_comments,
    normalize_ado_review_event,
    normalize_ado_thread_status,
    validate_comment_target,
    validate_provider_thread_id,
)
from .repo_config import Protocol, ResolvedRepoConfig, _validate_api_base
from .watch_contract import PRSnapshot

_API_VERSION = "api-version=7.1"
_MERGE_STRATEGIES = {
    "squash": "squash",
    "merge": "noFastForward",
    "rebase": "rebase",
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
        from .protocol_ado_auth_cache import invalidate_ado_aad_on_auth_rejection

        if invalidate_ado_aad_on_auth_rejection(status, content_type, token):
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
        target_commit = pr.get("lastMergeTargetCommit") or {}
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
        target_sha = str(target_commit.get("commitId") or "") if isinstance(target_commit, dict) else ""
        iteration_id: int | None = None
        merge_base_sha = ""
        try:
            lineage = _fetch_ado_pr_lineage(self, repo, number, config=config, token=tok, pr=pr)
            iteration_id = lineage.get("iteration_id")
            merge_base_sha = str(lineage.get("common_commit") or "")
            lineage_target = str(lineage.get("target_sha") or "")
            if lineage_target:
                target_sha = lineage_target
        except ProtocolError as exc:
            if exc.http_status != 404:
                raise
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
            "reviewers": _normalize_ado_reviewers(reviewers),
            "headRefName": str(pr.get("sourceRefName") or "").removeprefix("refs/heads/"),
            "baseRefName": str(pr.get("targetRefName") or "").removeprefix("refs/heads/"),
            "headRefOid": str(head_commit.get("commitId") or "") if isinstance(head_commit, dict) else "",
            "target_sha": target_sha,
            "merge_base_sha": merge_base_sha,
            "iteration_id": iteration_id,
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
        status_state, checks = _derive_ado_checks_state(statuses, latest_iteration_id=latest_iter)
        state = status_state
        repo_obj = pr.get("repository") or {}
        proj_obj = repo_obj.get("project") if isinstance(repo_obj, dict) else {}
        project_id = str(proj_obj.get("id") or "").strip() if isinstance(proj_obj, dict) else ""
        blocking_unmet: list[dict[str, str]] = []
        policy_available = False
        if project_id:
            try:
                pe = _fetch_policy_evaluations(
                    self, repo, number, project_id=project_id, config=config, token=tok,
                )
            except ProtocolError as exc:
                if exc.http_status != 404:
                    raise
            else:
                policy_available = True
                checks = [*checks, *pe.get("evaluations", [])]
                blocking_unmet = list(pe.get("blocking_unmet") or [])
                state = _combine_ado_checks_and_policy_state(status_state, str(pe.get("policy_state") or ""))
        result: dict[str, Any] = {
            "repo": repo,
            "number": number,
            "head_sha": head_sha,
            "state": state,
            "status_state": status_state,
            "checks": checks,
            "blocking_unmet_policies": blocking_unmet,
            "policy_evaluations_available": policy_available,
            "provider": "azure-devops",
        }
        if config.policy_config is not None:
            from .policy_extensions import evaluate_pr_policies

            raw_revs = pr.get("reviewers")
            rev_list = raw_revs if isinstance(raw_revs, list) else []
            revs = _normalize_ado_reviewers(rev_list)
            created_by = pr.get("createdBy") or {}
            author = (
                str(created_by.get("displayName") or created_by.get("uniqueName") or "")
                if isinstance(created_by, dict)
                else ""
            )
            raw_pr_status = str(pr.get("status") or "active").lower()
            norm_state = (
                "MERGED" if raw_pr_status == "completed"
                else ("CLOSED" if raw_pr_status == "abandoned" else "OPEN")
            )
            return evaluate_pr_policies(
                result,
                policy_config=config.policy_config,
                reviewers=revs,
                extra_secret_envs=(config.token_env,) if config.token_env else (),
                status={
                    "state": norm_state,
                    "isDraft": bool(pr.get("isDraft", False)),
                    "author": author,
                    "reviewDecision": _derive_ado_review_decision(rev_list),
                    "headRefName": str(pr.get("sourceRefName") or "").removeprefix("refs/heads/"),
                    "baseRefName": str(pr.get("targetRefName") or "").removeprefix("refs/heads/"),
                    "headRefOid": head_sha,
                    "autoComplete": bool(pr.get("autoCompleteSetBy")),
                    "iteration_id": latest_iter,
                },
            )
        return result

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
        paths: tuple[str, ...] = (),
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]:
        return _fetch_ado_diff(
            self, repo, number, paths=paths, config=config, token=token,
        )

    def get_file(
        self,
        repo: str,
        number: int | None,
        path: str,
        *,
        ref: str = "head",
        start_line: int | None = None,
        end_line: int | None = None,
        max_bytes: int = 262_144,
        config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]:
        return _fetch_ado_file(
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
        url = f"{self._pr_base(config, repo)}/{number}/threads?{_API_VERSION}"
        status, data = self._request("GET", url, token=tok)
        if status != 200 or not isinstance(data, dict):
            raise ProtocolError(
                f"Azure DevOps PR #{number} threads failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status),
                http_status=status,
            )
        return {
            "repo": repo,
            "number": number,
            "provider": "azure-devops",
            "supported": True,
            "threads": _extract_ado_threads(data.get("value") or []),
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

    def get_thread(
        self, repo: str, number: int, thread_id: str, *,
        config: ResolvedRepoConfig, token: ResolvedToken | None = None,
    ) -> dict[str, Any]:
        try:
            tid = validate_provider_thread_id(thread_id, protocol="azure-devops")
        except ValueError as exc:
            raise ProtocolError(str(exc)) from None
        tok = self._token(config, token)
        url = f"{self._pr_base(config, repo)}/{number}/threads/{tid}?{_API_VERSION}"
        status, data = self._request("GET", url, token=tok)
        if status != 200 or not isinstance(data, dict):
            raise ProtocolError(
                f"Azure DevOps thread #{tid} read failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status), http_status=status,
            )
        return data

    def post_comment(
        self, repo: str, number: int, body: str, *,
        path: str | None = None, line: int | None = None, end_line: int | None = None,
        side: str | None = None, thread_id: str | None = None, commit_sha: str = "",
        config: ResolvedRepoConfig, token: ResolvedToken | None = None, shadow_only: bool = False,
    ) -> dict[str, Any]:
        _ = commit_sha
        enforce_ado_mutation_allowed("post_comment", shadow_only=self.shadow_only or shadow_only)
        reject_disallowed_mention(body, what="comment")
        try:
            mode, anchor, raw_tid = validate_comment_target(
                path=path, line=line, end_line=end_line, side=side, thread_id=thread_id,
            )
        except ValueError as exc:
            raise ProtocolError(str(exc)) from None
        if mode == "reply":
            assert raw_tid is not None
            try:
                tid = validate_provider_thread_id(raw_tid, protocol="azure-devops")
            except ValueError as exc:
                raise ProtocolError(str(exc)) from None
            tok = self._token(config, token)
            url = f"{self._pr_base(config, repo)}/{number}/threads/{tid}/comments?{_API_VERSION}"
            status, data = self._request(
                "POST", url, token=tok,
                json_body={"content": body, "parentCommentId": 1, "commentType": 1},
            )
            if status not in (200, 201) or not isinstance(data, dict):
                raise ProtocolError(
                    f"Azure DevOps thread reply failed (HTTP {status}): {_error_detail(data)}",
                    transient=is_transient_status(status), http_status=status,
                )
            return {
                "repo": repo, "number": number, "thread_id": tid,
                "comment_id": str(data.get("id") or ""), "mode": "reply", "provider": "azure-devops",
            }
        tok = self._token(config, token)
        payload: dict[str, Any] = {
            "comments": [{"parentCommentId": 0, "content": body, "commentType": 1}],
            "status": "active",
        }
        ctx: dict[str, Any] | None = None
        if mode == "inline":
            assert anchor is not None
            ctx = build_ado_thread_context(anchor)
            payload["threadContext"] = ctx
        url = f"{self._pr_base(config, repo)}/{number}/threads?{_API_VERSION}"
        status, data = self._request("POST", url, token=tok, json_body=payload)
        if status not in (200, 201) or not isinstance(data, dict):
            raise ProtocolError(
                f"Azure DevOps comment failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status), http_status=status,
            )
        out: dict[str, Any] = {
            "repo": repo, "number": number, "thread_id": str(data.get("id") or ""), "provider": "azure-devops",
        }
        if mode == "inline" and anchor is not None and ctx is not None:
            out.update({
                "path": ctx["filePath"], "line": anchor["line"],
                "end_line": anchor["end_line"], "side": anchor["side"], "mode": "inline",
            })
        return out

    def submit_review(
        self, repo: str, number: int, *, event: str, body: str = "", commit_sha: str = "",
        comments: tuple[dict[str, Any], ...] = (), config: ResolvedRepoConfig,
        token: ResolvedToken | None = None, shadow_only: bool = False,
    ) -> dict[str, Any]:
        raw_vote = lookup_ado_vote_code(event)
        enforce_ado_mutation_allowed(
            "submit_review", shadow_only=self.shadow_only or shadow_only, vote=raw_vote,
        )
        canonical, vote = normalize_ado_review_event(event)
        if body:
            reject_disallowed_mention(body, what="review")
        validated_inline = normalize_ado_review_comments(comments)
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
        for anchor, text in validated_inline:
            t_url = f"{self._pr_base(config, repo)}/{number}/threads?{_API_VERSION}"
            t_status, t_data = self._request(
                "POST", t_url, token=tok,
                json_body={
                    "comments": [{"parentCommentId": 0, "content": text, "commentType": 1}],
                    "status": "active",
                    "threadContext": build_ado_thread_context(anchor),
                },
            )
            if t_status not in (200, 201) or not isinstance(t_data, dict):
                raise ProtocolError(
                    f"Azure DevOps inline review thread failed (HTTP {t_status}): {_error_detail(t_data)}",
                    transient=is_transient_status(t_status), http_status=t_status,
                )
            inline_thread_ids.append(str(t_data.get("id") or ""))

        if body.strip():
            self.post_comment(repo, number, body, config=config, token=tok)

        # COMMENTED must never PUT vote=0, which would erase an existing approval/rejection vote.
        # NO_VOTE explicitly sets vote=0 to clear an existing vote.
        if vote is None:
            return {
                "repo": repo, "number": number, "reviewer_id": "", "vote": None,
                "state": canonical, "inline_thread_ids": inline_thread_ids, "provider": "azure-devops",
            }

        uid = self._authenticated_user_id(config, tok)
        url = f"{self._pr_base(config, repo)}/{number}/reviewers/{quote(uid, safe='')}?{_API_VERSION}"
        status, data = self._request("PUT", url, token=tok, json_body={"vote": vote})
        if status not in (200, 201):
            raise ProtocolError(
                f"Azure DevOps vote submission failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status), http_status=status,
            )
        return {
            "repo": repo, "number": number, "reviewer_id": uid, "vote": vote,
            "state": canonical, "inline_thread_ids": inline_thread_ids, "provider": "azure-devops",
        }

    def set_thread_resolved(
        self, repo: str, number: int, thread_id: str, *, resolved: bool,
        resolution_status: str | None = None, config: ResolvedRepoConfig,
        token: ResolvedToken | None = None,
    ) -> dict[str, Any]:
        enforce_ado_mutation_allowed("set_thread_resolved", shadow_only=self.shadow_only)
        try:
            tid = validate_provider_thread_id(thread_id, protocol="azure-devops")
        except ValueError as exc:
            raise ProtocolError(str(exc)) from None
        target_status = normalize_ado_thread_status(resolution_status, resolved=resolved)
        tok = self._token(config, token)
        url = f"{self._pr_base(config, repo)}/{number}/threads/{tid}?{_API_VERSION}"
        status, data = self._request("PATCH", url, token=tok, json_body={"status": target_status})
        if status != 200:
            raise ProtocolError(
                f"Azure DevOps thread #{tid} update failed (HTTP {status}): {_error_detail(data)}",
                transient=is_transient_status(status), http_status=status,
            )
        return {
            "repo": repo, "number": number, "thread_id": tid,
            "status": target_status, "is_resolved": resolved, "provider": "azure-devops",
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
