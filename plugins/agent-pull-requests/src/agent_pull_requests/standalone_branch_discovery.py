"""Current-branch open pull request discovery and top-level CLI quickstart.

Discovers a unique open pull request for the current Git branch head in the
exact target repository when local worktree tracking is missing or stale.
Boundary: non-terminal local tracking entries whose recorded branch still
matches the current checkout branch stay on the fast local-tracking path
without extra forge queries; remotely closed/merged entries are surfaced by
the verb's own read and re-discovered once tracking becomes terminal or the
checkout switches branches.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .dynamic_subscriptions import _normalize_api_base
from .github_contract import parse_repo_slug
from .protocol_azure_devops import AzureDevOpsProtocolDriver
from .protocol_base import ProtocolError
from .protocol_drivers import get_protocol_driver, resolve_driver_and_config
from .protocol_gitea import GiteaProtocolDriver
from .protocol_github import GitHubProtocolDriver
from .repo_config import (
    ResolvedRepoConfig,
    _find_git_root,
    _git_output,
    _home_dir,
    _known_gitea_hosts,
    _load_project_config,
    _read_git_origin_url,
    _resolve_worktrees_root,
    parse_remote_slug_and_protocol,
)
from .repo_config_matching import api_bases_match
from .standalone_worktree import (
    _TERMINAL_TRACKING_STATES,
    _repo_from_pr_url,
    reconcile_discovered_tracked_pr,
)

TOP_LEVEL_HELP_DESCRIPTION = (
    "Provider-neutral pull-request commands for local worktrees and cross-repo targets.\n"
    "\n"
    "Quickstart:\n"
    "  agent-pull-requests status --json            # inspect the current branch pull request\n"
    "  agent-pull-requests checks --json            # inspect CI checks (or `threads --json`)\n"
    "  agent-pull-requests merge --dry-run --json   # verify merge gates before merging"
)

_GITHUB_HEAD_PRS_QUERY = (
    "query($owner: String!, $name: String!, $head: String!, $cursor: String) { "
    "repository(owner: $owner, name: $name) { "
    "pullRequests(first: 25, headRefName: $head, states: [OPEN], after: $cursor, "
    "orderBy: {field: UPDATED_AT, direction: DESC}) { "
    "pageInfo { hasNextPage endCursor } "
    "nodes { "
    "number title url state isDraft isCrossRepository "
    "headRepository { nameWithOwner } "
    "headRefName baseRefName headRefOid updatedAt "
    "} } } }"
)
_GITHUB_MAX_PAGES = 5
_ADO_PAGE_SIZE = 25
_ADO_MAX_PAGES = 5
_GITEA_PAGE_SIZE = 50
_GITEA_MAX_PAGES = 10
_FALLBACK_LIST_LIMIT = 100


def _current_checkout_branch(git_root: Path) -> str:
    raw = _git_output(git_root, "rev-parse", "--abbrev-ref", "HEAD")
    cleaned = raw.strip() if isinstance(raw, str) else ""
    if not cleaned or cleaned == "HEAD":
        return ""
    return cleaned


def tracked_entry_is_stale(
    tracked_entry: Mapping[str, Any] | None,
    *,
    cwd: Path,
) -> tuple[bool, str]:
    """Return ``(is_missing_or_stale, publication_branch_hint)`` for local tracking."""
    if tracked_entry is None:
        return True, ""
    raw_repo = tracked_entry.get("repo")
    raw_num = tracked_entry.get("number")
    tracked_branch = str(tracked_entry.get("branch") or "").strip()
    if not isinstance(raw_repo, str) or not raw_repo.strip() or type(raw_num) is not int or raw_num < 1:
        return True, tracked_branch
    state = str(tracked_entry.get("state") or "open").strip().lower()
    if state in _TERMINAL_TRACKING_STATES:
        return True, tracked_branch
    git_root = _find_git_root(cwd)
    if git_root is not None:
        local_branch = _current_checkout_branch(git_root)
        if local_branch and not local_branch.lower().startswith("worktree/"):
            if tracked_branch and tracked_branch != local_branch:
                return True, ""
    return False, ""


def _protected_branch_set(config: ResolvedRepoConfig) -> set[str]:
    protected = {b.strip() for b in config.protected_branches if isinstance(b, str) and b.strip()}
    if config.default_branch.strip():
        protected.add(config.default_branch.strip())
    protected.update({"main", "master"})
    return protected


def _resolve_checkout_branch_and_remote(
    git_root: Path,
    config: ResolvedRepoConfig,
    *,
    stale_branch_hint: str = "",
) -> tuple[str, str, str]:
    """Return ``(lookup_branch, remote_url, local_branch)`` or fail closed."""
    raw_branch = _git_output(git_root, "rev-parse", "--abbrev-ref", "HEAD")
    if raw_branch is None or not raw_branch.strip():
        raise ValueError(
            "no active pull request recorded for this worktree; "
            "pass --repo and --number explicitly"
        )
    local_branch = raw_branch.strip()
    if local_branch == "HEAD":
        raise ValueError(
            "cannot discover pull request for detached HEAD; "
            "pass --repo and --number explicitly"
        )
    if local_branch.lower().startswith("worktree/"):
        protected = _protected_branch_set(config)
        remote_name = (_git_output(git_root, "config", "--get", f"branch.{local_branch}.remote") or "").strip()
        merge_ref = (_git_output(git_root, "config", "--get", f"branch.{local_branch}.merge") or "").strip()
        if remote_name and merge_ref.startswith("refs/heads/"):
            candidate = merge_ref.removeprefix("refs/heads/").strip()
            remote_url = (_git_output(git_root, "remote", "get-url", remote_name) or "").strip()
            if (
                candidate
                and not candidate.lower().startswith("worktree/")
                and candidate not in protected
                and remote_url
            ):
                return candidate, remote_url, local_branch
        hint = stale_branch_hint.strip()
        if hint and not hint.lower().startswith("worktree/") and hint not in protected:
            origin_url = _read_git_origin_url(git_root)
            if origin_url:
                return hint, origin_url, local_branch
        raise ValueError(
            f"no active pull request recorded for this worktree "
            f"(branch {local_branch!r} has no verified publication branch); "
            "pass --repo and --number explicitly"
        )
    origin_url = _read_git_origin_url(git_root)
    return local_branch, origin_url, local_branch


def _verify_checkout_matches_target_repo(
    remote_url: str,
    config: ResolvedRepoConfig,
    *,
    home: Path | None = None,
    worktrees_home: Path | None = None,
) -> None:
    if not remote_url:
        raise ValueError(
            f"refusing branch pull request discovery: local checkout has no remote URL "
            f"matching {config.repo!r}; pass --repo and --number explicitly"
        )
    eff_home = _home_dir(home)
    wt_root, _ = _resolve_worktrees_root(eff_home, worktrees_home)
    gitea_hosts = _known_gitea_hosts(_load_project_config(wt_root))
    remote_slug, remote_proto, remote_api = parse_remote_slug_and_protocol(
        remote_url, gitea_hosts=gitea_hosts,
    )
    if not remote_slug or remote_slug.casefold() != config.repo.casefold():
        raise ValueError(
            f"refusing branch pull request discovery: checkout repository "
            f"{remote_slug or remote_url!r} does not match target repository {config.repo!r}; "
            "pass --repo and --number explicitly"
        )
    if remote_proto is not None and remote_proto != config.protocol:
        raise ValueError(
            f"refusing branch pull request discovery: checkout protocol {remote_proto!r} "
            f"does not match target protocol {config.protocol!r}; pass --repo and --number explicitly"
        )
    if config.protocol == "github":
        if not api_bases_match("github", remote_api, config.api_base):
            raise ValueError(
                f"refusing branch pull request discovery: checkout endpoint {remote_api or 'https://github.com'!r} "
                f"does not match target endpoint {config.api_base or 'https://github.com'!r}; "
                "pass --repo and --number explicitly"
            )
    else:
        norm_remote = _normalize_api_base(remote_api) if remote_api else ""
        norm_cfg = _normalize_api_base(config.api_base) if config.api_base else ""
        if norm_remote and norm_cfg and not api_bases_match(config.protocol, norm_remote, norm_cfg):
            raise ValueError(
                f"refusing branch pull request discovery: checkout endpoint {norm_remote!r} "
                f"does not match target endpoint {norm_cfg!r}; pass --repo and --number explicitly"
            )


def _driver_uses_builtin_list(driver: Any, cls: type[Any]) -> bool:
    return type(driver) is cls and "list_pulls" not in getattr(driver, "__dict__", {})


def _find_github_open_prs_for_branch(
    driver: GitHubProtocolDriver,
    repo: str,
    branch: str,
    *,
    config: ResolvedRepoConfig,
) -> tuple[list[dict[str, Any]], bool]:
    owner, name = parse_repo_slug(repo)
    tok = driver._token(config, None)
    matches: list[dict[str, Any]] = []
    seen: set[int] = set()
    cursor: str | None = None
    for _ in range(_GITHUB_MAX_PAGES):
        payload = driver._graphql(
            _GITHUB_HEAD_PRS_QUERY,
            {"owner": owner, "name": name, "head": branch, "cursor": cursor},
            config=config,
            token=tok,
        )
        repository = (payload.get("data") or {}).get("repository")
        prs_conn = repository.get("pullRequests") if isinstance(repository, dict) else None
        if not isinstance(prs_conn, dict):
            raise ProtocolError(f"GitHub open PR lookup returned unexpected payload for {repo}")
        nodes = prs_conn.get("nodes") or []
        for node in nodes:
            if not isinstance(node, dict):
                continue
            num = int(node.get("number") or 0)
            if num <= 0 or num in seen:
                continue
            if str(node.get("state") or "OPEN").upper() != "OPEN":
                continue
            if str(node.get("headRefName") or "") != branch:
                continue
            head_repo_obj = node.get("headRepository")
            head_repo = (
                str(head_repo_obj.get("nameWithOwner") or "").strip()
                if isinstance(head_repo_obj, dict)
                else ""
            )
            if node.get("isCrossRepository") is not False or head_repo.casefold() != repo.casefold():
                continue
            seen.add(num)
            matches.append({
                "number": num,
                "url": str(node.get("url") or ""),
                "base": str(node.get("baseRefName") or ""),
            })
            if len(matches) >= 2:
                return matches, True
        page_info = prs_conn.get("pageInfo") or {}
        if not isinstance(page_info, dict) or not page_info.get("hasNextPage"):
            return matches, True
        next_cursor = page_info.get("endCursor")
        if not isinstance(next_cursor, str) or not next_cursor:
            return matches, False
        cursor = next_cursor
    return matches, False


def _find_ado_open_prs_for_branch(
    driver: AzureDevOpsProtocolDriver,
    repo: str,
    branch: str,
    *,
    config: ResolvedRepoConfig,
) -> tuple[list[dict[str, Any]], bool]:
    tok = driver._token(config, None)
    encoded_ref = quote(f"refs/heads/{branch}", safe="")
    matches: list[dict[str, Any]] = []
    seen: set[int] = set()
    for page in range(_ADO_MAX_PAGES):
        skip = page * _ADO_PAGE_SIZE
        url = (
            f"{driver._pr_base(config, repo)}?searchCriteria.status=active"
            f"&searchCriteria.sourceRefName={encoded_ref}"
            f"&$top={_ADO_PAGE_SIZE}&$skip={skip}&api-version=7.1"
        )
        status, data = driver._request("GET", url, token=tok)
        if status != 200 or not isinstance(data, dict):
            raise ProtocolError(
                f"Azure DevOps open PR lookup failed (HTTP {status})",
                http_status=status,
            )
        batch = data.get("value")
        if not isinstance(batch, list):
            raise ProtocolError("Azure DevOps open PR lookup returned non-list value")
        for pr in batch:
            if not isinstance(pr, dict):
                continue
            driver._verify_repo_target(pr, repo)
            if pr.get("forkSource"):
                continue
            num = int(pr.get("pullRequestId") or 0)
            if num <= 0 or num in seen:
                continue
            if str(pr.get("status") or "active").lower() != "active":
                continue
            source_branch = str(pr.get("sourceRefName") or "").removeprefix("refs/heads/")
            if source_branch != branch:
                continue
            seen.add(num)
            matches.append({
                "number": num,
                "url": driver._web_url(config, repo, num),
                "base": str(pr.get("targetRefName") or "").removeprefix("refs/heads/"),
            })
            if len(matches) >= 2:
                return matches, True
        if len(batch) < _ADO_PAGE_SIZE:
            return matches, True
    return matches, False


def _find_gitea_open_prs_for_branch(
    driver: GiteaProtocolDriver,
    repo: str,
    branch: str,
    *,
    config: ResolvedRepoConfig,
) -> tuple[list[dict[str, Any]], bool]:
    tok = driver._token(config, None)
    matches: list[dict[str, Any]] = []
    seen: set[int] = set()
    for page in range(1, _GITEA_MAX_PAGES + 1):
        status, batch = driver._request(
            "GET",
            f"{driver._repo_path(repo)}/pulls?state=open&limit={_GITEA_PAGE_SIZE}&page={page}&sort=recentupdate",
            config=config,
            token=tok,
            retries=2,
        )
        if status != 200 or not isinstance(batch, list):
            raise ProtocolError(f"Gitea open PR lookup failed (HTTP {status})", http_status=status)
        for pr in batch:
            if not isinstance(pr, dict):
                continue
            if bool(pr.get("merged", False)) or str(pr.get("state") or "open").lower() != "open":
                continue
            num = int(pr.get("number") or 0)
            if num <= 0 or num in seen:
                continue
            head = pr.get("head")
            base = pr.get("base")
            if not isinstance(head, dict) or str(head.get("ref") or "") != branch:
                continue
            head_repo = head.get("repo")
            head_full = str(head_repo.get("full_name") or "").strip() if isinstance(head_repo, dict) else ""
            if not head_full or head_full.casefold() != repo.casefold():
                continue
            if isinstance(base, dict) and isinstance(base.get("repo"), dict):
                base_full = str(base["repo"].get("full_name") or "").strip()
                if base_full and base_full.casefold() != repo.casefold():
                    continue
            seen.add(num)
            matches.append({
                "number": num,
                "url": str(pr.get("html_url") or ""),
                "base": str(base.get("ref") or "") if isinstance(base, dict) else "",
            })
            if len(matches) >= 2:
                return matches, True
        if len(batch) < _GITEA_PAGE_SIZE:
            return matches, True
    return matches, False


def _verify_fallback_candidate_source(
    driver: Any,
    repo: str,
    number: int,
    item: Mapping[str, Any],
    *,
    config: ResolvedRepoConfig,
) -> bool:
    if item.get("forkSource"):
        return False
    if item.get("isCrossRepository") is True:
        return False
    head_repo = str(item.get("headRepository") or item.get("head_repo") or "").strip()
    if head_repo:
        return head_repo.casefold() == repo.casefold()
    if item.get("isCrossRepository") is False:
        return True
    if config.protocol in {"github", "gitea"} and callable(getattr(driver, "get_status", None)):
        status = driver.get_status(repo, number, config=config)
        if not isinstance(status, Mapping):
            return False
        if status.get("forkSource") or status.get("isCrossRepository") is True:
            return False
        st_head_repo = str(status.get("headRepository") or status.get("head_repo") or "").strip()
        if st_head_repo and st_head_repo.casefold() != repo.casefold():
            return False
    return True


def _find_open_prs_for_branch(
    driver: Any,
    repo: str,
    branch: str,
    *,
    config: ResolvedRepoConfig,
) -> tuple[list[dict[str, Any]], bool]:
    if _driver_uses_builtin_list(driver, GitHubProtocolDriver):
        return _find_github_open_prs_for_branch(driver, repo, branch, config=config)
    if _driver_uses_builtin_list(driver, AzureDevOpsProtocolDriver):
        return _find_ado_open_prs_for_branch(driver, repo, branch, config=config)
    if _driver_uses_builtin_list(driver, GiteaProtocolDriver):
        return _find_gitea_open_prs_for_branch(driver, repo, branch, config=config)

    pulls = driver.list_pulls(repo, state="open", limit=_FALLBACK_LIST_LIMIT, config=config)
    complete = len(pulls) < _FALLBACK_LIST_LIMIT
    matches: list[dict[str, Any]] = []
    seen: set[int] = set()
    for item in pulls:
        if not isinstance(item, Mapping):
            continue
        num = int(item.get("number") or 0)
        if num <= 0 or num in seen:
            continue
        raw_state = str(item.get("state") or "OPEN").strip().upper()
        if raw_state not in {"OPEN", "ACTIVE"}:
            continue
        item_repo = str(item.get("repo") or "").strip()
        if item_repo and item_repo.casefold() != repo.casefold():
            continue
        item_url = str(item.get("url") or "").strip()
        url_repo = _repo_from_pr_url(item_url) if item_url else None
        if url_repo and url_repo.casefold() != repo.casefold():
            continue
        cand_head = str(item.get("headRefName") or item.get("head_branch") or "").strip().removeprefix("refs/heads/")
        if cand_head != branch:
            continue
        if not _verify_fallback_candidate_source(driver, repo, num, item, config=config):
            continue
        seen.add(num)
        matches.append({
            "number": num,
            "url": item_url,
            "base": str(item.get("baseRefName") or item.get("base_branch") or "").strip().removeprefix("refs/heads/"),
        })
        if len(matches) >= 2:
            return matches, True
    return matches, complete


def discover_and_reconcile_branch_pr(
    args: argparse.Namespace,
    *,
    cwd: Path,
    project: str | None,
    explicit_repo: str | None,
    protocol: str | None,
    perspective: str | None,
    api_base: str,
    verb: str,
    state_root: Path | None,
    stale_branch_hint: str = "",
) -> tuple[str, int, ResolvedRepoConfig, Any]:
    """Discover a unique open PR for the current Git branch and reconcile local tracking."""
    git_root = _find_git_root(cwd)
    if git_root is None:
        raise ValueError(
            "no active pull request recorded for this worktree; "
            "pass --repo and --number explicitly"
        )
    _driver, config = resolve_driver_and_config(
        repo=explicit_repo,
        protocol=protocol,
        perspective=perspective,
        api_base=api_base,
        project=project,
        verb=verb,
        cwd=cwd,
    )
    master_client: Any = None
    if state_root is not None and not getattr(args, "local_only", False):
        from .standalone_subscriptions import refine_config_from_master

        config, master_client = refine_config_from_master(
            args, config.repo, config, state_root=state_root,
        )
    lookup_branch, remote_url, local_branch = _resolve_checkout_branch_and_remote(
        git_root, config, stale_branch_hint=stale_branch_hint,
    )
    _verify_checkout_matches_target_repo(remote_url, config)

    driver = get_protocol_driver(config.protocol)
    matches, complete = _find_open_prs_for_branch(
        driver, config.repo, lookup_branch, config=config,
    )
    if len(matches) > 1:
        ordered = sorted(matches, key=lambda m: int(m["number"]))
        summary = ", ".join(
            f"#{m['number']} (base: {m['base']})" if m.get("base") else f"#{m['number']}"
            for m in ordered
        )
        raise ValueError(
            f"ambiguous open pull requests for branch {lookup_branch!r} in {config.repo}: "
            f"{summary}; pass --repo and --number explicitly"
        )
    if not complete:
        raise ValueError(
            f"open pull request lookup for branch {lookup_branch!r} in {config.repo} "
            "was incomplete (more pages remain); pass --repo and --number explicitly"
        )
    if not matches:
        raise ValueError(
            f"no open pull request found for branch {lookup_branch!r} in {config.repo}; "
            "pass --repo and --number explicitly"
        )

    matched = matches[0]
    matched_number = int(matched["number"])
    matched_url = str(matched.get("url") or "")
    if not getattr(args, "dry_run", False):
        reconcile_discovered_tracked_pr(
            cwd,
            repo=config.repo,
            number=matched_number,
            branch=lookup_branch,
            url=matched_url,
            protocol=config.protocol,
            api_base=config.api_base,
            local_branch=local_branch,
            project=project,
        )
    return config.repo, matched_number, config, master_client
