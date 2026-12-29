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
from dataclasses import dataclass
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
    extract_tracked_pr_binding,
    reconcile_discovered_tracked_pr,
)


@dataclass(frozen=True)
class PublicationHint:
    """Verified repository/provider/endpoint-bound publication branch hint from local tracking."""

    branch: str
    repo: str
    protocol: str
    api_base: str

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


def _build_publication_hint(tracked_entry: Mapping[str, Any] | None) -> PublicationHint | None:
    if not isinstance(tracked_entry, Mapping):
        return None
    branch = str(tracked_entry.get("branch") or "").strip()
    repo = str(tracked_entry.get("repo") or "").strip()
    if not branch or not repo:
        return None
    proto, api_base = extract_tracked_pr_binding(dict(tracked_entry))
    return PublicationHint(branch=branch, repo=repo, protocol=proto, api_base=api_base)


def _hint_matches_target(hint: PublicationHint | None, config: ResolvedRepoConfig) -> bool:
    if hint is None or not hint.branch or not hint.repo:
        return False
    if hint.repo.casefold() != config.repo.casefold():
        return False
    if hint.protocol and hint.protocol != config.protocol:
        return False
    if config.protocol == "github":
        return api_bases_match("github", hint.api_base, config.api_base)
    norm_hint = _normalize_api_base(hint.api_base) if hint.api_base else ""
    norm_cfg = _normalize_api_base(config.api_base) if config.api_base else ""
    if norm_hint and norm_cfg:
        return api_bases_match(config.protocol, norm_hint, norm_cfg)
    if norm_hint and not norm_cfg:
        return False
    return True


def tracked_entry_is_stale(
    tracked_entry: Mapping[str, Any] | None,
    *,
    cwd: Path,
) -> tuple[bool, PublicationHint | None]:
    """Return ``(is_missing_or_stale, publication_branch_hint)`` for local tracking."""
    if tracked_entry is None:
        return True, None
    raw_repo = tracked_entry.get("repo")
    raw_num = tracked_entry.get("number")
    tracked_branch = str(tracked_entry.get("branch") or "").strip()
    hint = _build_publication_hint(tracked_entry)
    if not isinstance(raw_repo, str) or not raw_repo.strip() or type(raw_num) is not int or raw_num < 1:
        return True, hint
    state = str(tracked_entry.get("state") or "open").strip().lower()
    if state in _TERMINAL_TRACKING_STATES:
        return True, hint
    git_root = _find_git_root(cwd)
    if git_root is not None:
        local_branch = _current_checkout_branch(git_root)
        if local_branch and not local_branch.lower().startswith("worktree/"):
            if tracked_branch and tracked_branch != local_branch:
                return True, None
    return False, None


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
    stale_hint: PublicationHint | None = None,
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
        if (
            stale_hint is not None
            and _hint_matches_target(stale_hint, config)
            and not stale_hint.branch.lower().startswith("worktree/")
            and stale_hint.branch not in protected
        ):
            origin_url = _read_git_origin_url(git_root)
            if origin_url:
                return stale_hint.branch, origin_url, local_branch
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
    skip = 0
    for _ in range(_ADO_MAX_PAGES):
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
        if not batch:
            return matches, True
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
        skip += len(batch)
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
        if not batch:
            return matches, True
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


def has_cached_terminal_observation(
    repo: str,
    number: int,
    *,
    config: ResolvedRepoConfig,
    state_root: Path | None,
) -> bool:
    """Return True when the freshest local subscription snapshot for ``(repo, number)`` is terminal."""
    if state_root is None:
        return False
    from .dynamic_subscriptions import DynamicSubscriptionStore

    norm_api = _normalize_api_base(config.api_base)
    store = DynamicSubscriptionStore(state_root=state_root, persist=True)
    subs = store.list_subscriptions(
        repo=repo,
        protocol=config.protocol,
        api_base=norm_api,
        include_retired=True,
    )
    freshest_ts = -1.0
    freshest_snap: Mapping[str, Any] | None = None
    for sub in subs:
        if sub.get("number") != number:
            continue
        snap = sub.get("last_snapshot")
        if not isinstance(snap, Mapping):
            continue
        obs = float(snap.get("observed_at") or 0.0)
        if obs >= freshest_ts:
            freshest_ts = obs
            freshest_snap = snap
    if freshest_snap is None:
        return False
    return bool(freshest_snap.get("merged", False)) or str(freshest_snap.get("pr_state") or "").strip().lower() == "closed"


def _discover_unique_open_pr(
    args: argparse.Namespace,
    *,
    cwd: Path,
    project: str | None,
    config: ResolvedRepoConfig,
    stale_hint: PublicationHint | None = None,
    expected_stale_number: int | None = None,
    return_none_on_absent: bool = False,
) -> int | None:
    git_root = _find_git_root(cwd)
    if git_root is None:
        if return_none_on_absent:
            return None
        raise ValueError(
            "no active pull request recorded for this worktree; "
            "pass --repo and --number explicitly"
        )
    try:
        lookup_branch, remote_url, local_branch = _resolve_checkout_branch_and_remote(
            git_root, config, stale_hint=stale_hint,
        )
        _verify_checkout_matches_target_repo(remote_url, config)
    except ValueError:
        if return_none_on_absent:
            return None
        raise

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
        if return_none_on_absent:
            return None
        raise ValueError(
            f"no open pull request found for branch {lookup_branch!r} in {config.repo}; "
            "pass --repo and --number explicitly"
        )

    matched = matches[0]
    matched_number = int(matched["number"])
    matched_url = str(matched.get("url") or "")
    if not getattr(args, "dry_run", False):
        outcome = reconcile_discovered_tracked_pr(
            cwd,
            repo=config.repo,
            number=matched_number,
            branch=lookup_branch,
            url=matched_url,
            protocol=config.protocol,
            api_base=config.api_base,
            local_branch=local_branch,
            expected_stale_number=expected_stale_number,
            project=project,
        )
        if outcome == "conflict":
            raise ValueError(
                f"worktree pull request tracking changed concurrently while discovering "
                f"branch {lookup_branch!r} in {config.repo}; re-run or pass --repo and --number explicitly"
            )
    return matched_number


def try_rediscover_after_terminal(
    args: argparse.Namespace,
    *,
    cwd: Path,
    project: str | None,
    stale_number: int,
    config: ResolvedRepoConfig,
    tracked_entry: Mapping[str, Any] | None = None,
) -> int | None:
    """Retry branch discovery after an authoritative terminal observation on a tracked PR.

    Returns the replacement PR number on a unique match, ``None`` when no open replacement
    exists (allowing callers to surface the terminal PR cleanly), or raises ``ValueError``
    on ambiguity, incomplete pagination, or concurrent tracking conflict.
    """
    hint = _build_publication_hint(tracked_entry)
    replacement = _discover_unique_open_pr(
        args,
        cwd=cwd,
        project=project,
        config=config,
        stale_hint=hint,
        expected_stale_number=stale_number,
        return_none_on_absent=True,
    )
    if replacement is None or replacement == stale_number:
        return None
    return replacement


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
    stale_hint: PublicationHint | None = None,
) -> tuple[str, int, ResolvedRepoConfig, Any]:
    """Discover a unique open PR for the current Git branch and reconcile local tracking."""
    if _find_git_root(cwd) is None:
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
    matched_number = _discover_unique_open_pr(
        args,
        cwd=cwd,
        project=project,
        config=config,
        stale_hint=stale_hint,
    )
    assert matched_number is not None
    return config.repo, matched_number, config, master_client


def resolve_cached_terminal_replacement(
    args: argparse.Namespace,
    *,
    cwd: Path,
    project: str | None,
    repo: str,
    number: int,
    config: ResolvedRepoConfig,
    state_root: Path | None,
    tracked_entry: Mapping[str, Any],
) -> int:
    """Return a replacement PR number when local cache already marks ``number`` terminal."""
    if not has_cached_terminal_observation(repo, number, config=config, state_root=state_root):
        return number
    replacement = try_rediscover_after_terminal(
        args,
        cwd=cwd,
        project=project,
        stale_number=number,
        config=config,
        tracked_entry=tracked_entry,
    )
    return replacement if replacement is not None else number


def rediscover_status_if_terminal(
    args: argparse.Namespace,
    *,
    repo: str,
    number: int,
    status: dict[str, Any],
    config: ResolvedRepoConfig,
    want_threads: bool,
    want_resolve: bool,
    watch_request: Any,
    state_root: Path,
    master_config: Any,
    master_client: Any,
    status_override: Any,
) -> dict[str, Any]:
    """Re-discover and re-fetch status when an implicit tracked PR returned a terminal state."""
    if want_resolve or getattr(args, "number", None) is not None:
        return status
    raw_state = str(status.get("state") or "").upper()
    if not bool(status.get("merged", False)) and raw_state not in {"MERGED", "CLOSED"}:
        return status
    from .standalone_cli import resolve_cwd, resolve_project
    from .standalone_subscriptions import enroll_for_read
    from .standalone_worktree import resolve_active_tracked_pr_entry

    cwd = resolve_cwd(args)
    proj = resolve_project(args)
    replacement = try_rediscover_after_terminal(
        args,
        cwd=cwd,
        project=proj,
        stale_number=number,
        config=config,
        tracked_entry=resolve_active_tracked_pr_entry(cwd, project=proj),
    )
    if replacement is None:
        return status
    enroll_for_read(
        repo,
        replacement,
        config=config,
        watch_request=watch_request,
        state_root=state_root,
        master_config=master_config,
        master_client=master_client,
    )
    if status_override is not None:
        res: dict[str, Any] = status_override(repo, replacement)
        return res
    from .pr_state_cache_ops import cached_read_status_with_threads

    return cached_read_status_with_threads(
        get_protocol_driver(config.protocol),
        repo,
        replacement,
        config=config,
        want_threads=want_threads,
        resolve_threads=False,
        force_refresh=bool(getattr(args, "direct", False) or getattr(args, "refresh", False)),
        watch_request=watch_request,
        state_root=state_root,
    )


def rediscover_merge_status_if_terminal(
    args: argparse.Namespace,
    *,
    driver: Any,
    repo: str,
    number: int,
    pr_status: dict[str, Any],
    config: ResolvedRepoConfig,
    raw_key: str,
    token: Any = None,
) -> tuple[int, dict[str, Any]]:
    """Re-discover and re-fetch merge status when an implicit unkeyed merge hits a terminal PR."""
    if raw_key or getattr(args, "number", None) is not None:
        return number, pr_status
    if str(pr_status.get("state") or "OPEN").upper() == "OPEN":
        return number, pr_status
    from .standalone_cli import resolve_cwd, resolve_project
    from .standalone_worktree import resolve_active_tracked_pr_entry

    cwd = resolve_cwd(args)
    proj = resolve_project(args)
    replacement = try_rediscover_after_terminal(
        args,
        cwd=cwd,
        project=proj,
        stale_number=number,
        config=config,
        tracked_entry=resolve_active_tracked_pr_entry(cwd, project=proj),
    )
    if replacement is None:
        return number, pr_status
    new_status = (
        driver.get_status(repo, replacement, config=config, token=token)
        if token is not None
        else driver.get_status(repo, replacement, config=config)
    )
    return replacement, new_status
