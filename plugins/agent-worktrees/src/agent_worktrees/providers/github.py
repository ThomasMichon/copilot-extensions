"""GitHub PR provider through gh and repository-bound credential support.

Explicit configuration supplies tokens; inventory reads verify the selected
account before enumerating a repository.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from typing import Any
from urllib.parse import quote, urlparse

from ..pr_bar import Snapshot as BarSnapshot
from ..pr_contract import Comment, CommentThread, PRDiff, PRSnapshot, RepoPolicy, Review, ReviewNudgeResult, ThreadsResult
from ..pr_checks import ChecksReport
from .base import ProviderError, PRScope, PullResult, reject_copilot_mention, run_cli
from .pr_source import github_source, pull_payload, source_text
from .observation_credentials import (
    MAX_SNAPSHOT_REQUESTS, CredentialSource, ObservationCredentialError, ObservationCredentials,
    github_endpoint, github_request,
)
from .observation_http import github_environment, github_reader
from .shadow_only import enforce_mutation_allowed


# HTTP statuses worth retrying (network / 5xx / 429 / 408); 4xx (auth / not-found
# / bad-request) is permanent. gh surfaces the upstream status in its stderr as
# "HTTP <code>", so a snapshot read classifies retryability by scanning for one
# of these markers (mirrors gitea's numeric ``_is_transient``).
_GH_TRANSIENT_HTTP = ("http 408", "http 429", "http 500", "http 502",
                      "http 503", "http 504")


def _gh_detail_is_transient(detail: str) -> bool:
    """True when a ``gh`` failure string names a retryable condition.
    Scans the CLI error text for a transient HTTP status marker or a network-level
    hiccup (timeout / connection reset). Everything else -- a 4xx, a bad token, a
    missing PR -- is permanent, so ``pr-watch`` fails fast instead of hanging the
    full timeout on a guaranteed failure.
    """
    low = detail.lower()
    if any(marker in low for marker in _GH_TRANSIENT_HTTP):
        return True
    return any(
        sig in low
        for sig in ("timeout", "timed out", "connection reset",
                    "connection refused", "temporarily unavailable", "eof")
    )


#: GitHub's ``repos/{owner}/{repo}`` payload carries a ``permissions`` object
#: of booleans for the *authenticated* identity -- the acting token/CLI-login,
#: never a config value. Highest-to-lowest so one true bit wins.
_GH_PERMISSION_PRIORITY = ("admin", "maintain", "push", "triage", "pull")
#: GitHub's boolean key -> the provider-neutral token ``actor_merge_authority``
#: understands (``push`` is GitHub's name for write access).
_GH_PERMISSION_TOKEN = {
    "admin": "admin", "maintain": "maintain", "push": "write",
    "triage": "triage", "pull": "read",
}


def _github_viewer_permission(permissions: object) -> str:
    """Normalize ``repos/{owner}/{repo}.permissions`` to a merge-authority token.

    Returns ``""`` when the payload is missing/malformed or every bit is false
    (an authenticated call always has at least ``pull`` true for a repo it can
    see, so all-false means the field wasn't populated -- report unknown, not a
    confident "none"). A bit must be the actual boolean ``True`` -- a malformed
    payload with e.g. ``"push": "false"`` (a truthy string) must never
    normalize to write access.
    """
    if not isinstance(permissions, dict):
        return ""
    for bit in _GH_PERMISSION_PRIORITY:
        if permissions.get(bit) is True:
            return _GH_PERMISSION_TOKEN[bit]
    return ""


class GitHubProvider:
    """Open + query pull requests on GitHub via the ``gh`` CLI."""

    name = "github"

    def __init__(self, *, report_capture: Any = None) -> None:
        self._report_capture = report_capture

    def confirm_no_pull_by_head_v1(self, repo: str, head: str, *, api_base: str = "", token: str | None = None, known_terminal: dict[int, str] | None = None) -> bool:
        from .github_head_absence import confirm
        return bool(confirm(self, repo, head, api_base=api_base, token=token, known_terminal=known_terminal))

    def authority_endpoint(self, api_base: str = "") -> str:
        configured = (api_base or "").strip()
        if configured:
            parsed = urlparse(
                configured if "://" in configured else f"//{configured}"
            )
            if parsed.hostname:
                endpoint = parsed.hostname.lower()
                if parsed.port is not None:
                    endpoint = f"{endpoint}:{parsed.port}"
                return "github.com" if endpoint in ("api.github.com", "api.github.com:443") else endpoint
        host = (os.environ.get("GH_HOST") or "github.com").strip().lower()
        return "github.com" if host in ("api.github.com", "api.github.com:443") else host

    def _env(self, token: str | None, *, host: str = "") -> dict[str, str]:
        env: dict[str, str] = {}
        if token:
            env["GH_TOKEN"] = token
            if host and host != "github.com":
                env["GH_ENTERPRISE_TOKEN"] = token
        if host:
            # `gh pr merge`/`gh pr merge --auto` have no `--hostname` flag (unlike
            # `gh api`) -- GH_HOST is the only way to pin them to a non-default
            # host, matching authority_endpoint(api_base) so a merge never runs
            # against a different host than the one viewer_permission verified.
            env["GH_HOST"] = host
        return env

    def create_pull(self, scope: PRScope, *, token: str | None = None) -> PullResult:
        enforce_mutation_allowed("create_pull", provider=self.name)
        reject_copilot_mention(scope.title, what="PR title")
        reject_copilot_mention(scope.body, what="PR description")
        args = [
            "gh", "pr", "create",
            "--repo", scope.repo,
            "--head", scope.head,
            "--base", scope.base,
            "--title", scope.title,
            "--body", scope.body,
        ]
        if scope.draft:
            args.append("--draft")
        for label in scope.labels:
            args += ["--label", label]
        env = self._env(token, host=self.authority_endpoint(scope.api_base))
        proc = run_cli(args, env=env)
        if proc.returncode != 0:
            raise ProviderError(
                f"gh pr create failed for {scope.repo} "
                f"{scope.head}->{scope.base}: {proc.stderr.strip() or proc.stdout.strip()}"
            )
        # gh prints the PR URL on stdout; derive the number from the trailing path.
        url = proc.stdout.strip().splitlines()[-1].strip() if proc.stdout.strip() else ""
        number = self._number_from_url(url)
        return PullResult(url=url, number=number, state="open")

    @staticmethod
    def _number_from_url(url: str) -> int | None:
        tail = url.rstrip("/").rsplit("/", 1)[-1] if url else ""
        return int(tail) if tail.isdigit() else None

    def get_publication_labels(self, repo: str, number: int, *, api_base: str = "", token: str | None = None) -> tuple[str, ...]:
        args = ["gh", "api", f"repos/{repo}/issues/{number}/labels", "--paginate", "--slurp"]
        proc = run_cli(args, env=self._env(token, host=self.authority_endpoint(api_base)))
        if proc.returncode:
            raise ProviderError(f"Publication-label read failed: {proc.stderr.strip()}")
        data = json.loads(proc.stdout)
        if not isinstance(data, list) or any(not isinstance(page, list) for page in data):
            raise ProviderError("Malformed publication-label pages")
        data = [item for page in data for item in page]
        if not isinstance(data, list) or any(
                not isinstance(item, dict) or not isinstance(item.get("name"), str) for item in data):
            raise ProviderError("Malformed publication-label response")
        return tuple(item["name"] for item in data)

    def add_publication_labels(self, repo: str, number: int, labels: tuple[str, ...], *, api_base: str = "", token: str | None = None) -> None:
        enforce_mutation_allowed("add_publication_labels", provider=self.name)
        args = ["gh", "api", "--method", "POST", f"repos/{repo}/issues/{number}/labels"]
        for label in labels:
            args.extend(["-f", f"labels[]={label}"])
        proc = run_cli(args, env=self._env(token, host=self.authority_endpoint(api_base)))
        if proc.returncode:
            raise ProviderError(f"Publication-label addition failed: {proc.stderr.strip()}")

    def get_pull(
        self, repo: str, number: int, *, api_base: str = "", token: str | None = None
    ) -> PullResult:
        host = self.authority_endpoint(api_base)
        proc = run_cli(
            [
                "gh", "pr", "view", str(number),
                "--repo", repo,
                "--json", "url,number,state,headRefOid,baseRefName,headRefName,headRepository",
            ],
            env=self._env(token, host=host),
        )
        if proc.returncode != 0:
            raise ProviderError(
                f"gh pr view #{number} failed for {repo}: {proc.stderr.strip()}"
            )
        data = pull_payload(proc.stdout)
        # gh reports state as OPEN | CLOSED | MERGED; "merged" is the
        # authoritative landed signal.
        state = str(data.get("state", "open")).lower() or "open"
        source = github_source(data)
        return PullResult(
            url=str(data.get("url", "")),
            number=int(data.get("number", number)),
            state=state,
            merged=(state == "merged"),
            # Lightweight lifecycle/source observation avoids reviews/checks.
            # A nullable head (e.g. a deleted ref) is unknown, not a stringified
            # null or non-string identity.
            head_sha=source_text(data, "headRefOid"),
            base_ref=source_text(data, "baseRefName"),
            head_ref=source["head_ref"],
            head_url=source["head_url"],
        )

    def observe_head(self, repo: str, number: int, *, api_base: str = "", token: str | None = None) -> PullResult:
        """Read the exact head and GitHub's HTTP ``Date`` in one response."""
        from . import github_observation
        obs_head: Any = github_observation.observe_head
        res: PullResult = obs_head(self, repo, number, api_base=api_base, token=token, run=run_cli)
        return res

    def observe_branch(self, repo: str, branch: str, *, api_base: str = "", token: str | None = None) -> dict[str, str]:
        """Read an exact authoritative remote branch tip, never local Git state."""
        from . import github_observation
        obs_branch: Any = github_observation.observe_branch
        res: dict[str, str] = obs_branch(self, repo, branch, api_base=api_base, token=token, run=run_cli)
        return res

    def publish_source_marker(
        self, repo: str, number: int, marker: str, *, api_base: str = "", token: str | None = None,
    ) -> str:
        enforce_mutation_allowed("publish_source_marker", provider=self.name)
        reject_copilot_mention(marker)
        proc = run_cli(
            ["gh", "pr", "comment", str(number), "--repo", repo, "--body", marker],
            env=self._env(token, host=self.authority_endpoint(api_base)),
        )
        if proc.returncode != 0:
            return f"gh pr comment #{number} failed for {repo}: {proc.stderr.strip() or proc.stdout.strip()}"
        return ""

    def remove_label(
        self, repo: str, number: int, label: str, *, api_base: str = "",
        token: str | None = None,
    ) -> str:
        """Remove ``label`` from an existing PR via ``gh api``."""
        enforce_mutation_allowed("remove_label", provider=self.name)
        host = self.authority_endpoint(api_base)
        label_path = quote(label, safe="")
        proc = run_cli(
            [
                "gh", "api", "--hostname", host,
                "--method", "DELETE",
                f"/repos/{repo}/issues/{number}/labels/{label_path}",
            ],
            env=self._env(token, host=host),
        )
        if proc.returncode == 0:
            return ""
        detail = (proc.stderr.strip() or proc.stdout.strip())
        if "HTTP 404" in detail or "Not Found" in detail:
            return ""
        return f"gh label removal failed for {repo}#{number}: {detail}"

    def mark_ready(
        self, repo: str, number: int, *, api_base: str = "",
        token: str | None = None, title: str = "",
        wip_title_prefixes: tuple[str, ...] = (),
    ) -> str:
        """Move a native draft PR to ready-for-review via ``gh pr ready``."""
        enforce_mutation_allowed("mark_ready", provider=self.name)
        _ = (title, wip_title_prefixes)
        proc = run_cli(
            ["gh", "pr", "ready", str(number), "--repo", repo],
            env=self._env(token, host=self.authority_endpoint(api_base)),
        )
        if proc.returncode == 0:
            return ""
        detail = (proc.stderr.strip() or proc.stdout.strip())
        if "not a draft" in detail.lower() or "already ready" in detail.lower():
            return (
                f"PR #{number} in {repo} is not in draft state; nothing to "
                f"un-draft ({detail})."
            )
        return f"gh pr ready failed for {repo}#{number}: {detail}"

    def get_snapshot(
        self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
        strict_safety: bool = False,
        credential_source: CredentialSource | None = None,
    ) -> PRSnapshot:
        """Fetch the full review/mergeability/lifecycle snapshot for pr-watch.
        Mirrors the gitea provider over GitHub's REST API (near-identical
        ``pulls`` shape): one read of the PR object plus the paginated
        reviews list -- REST ``/pulls/{n}/reviews``, so each review carries
        the **numeric** ``id`` the watch cursor keys off (``gh pr view`` only
        exposes GraphQL node ids). ``checks_state`` folds GitHub's two
        independent signals (legacy commit statuses + Actions check-runs)
        into the provider-neutral vocabulary. ``api_base`` may identify a
        GitHub Enterprise host; otherwise ambient ``GH_HOST``/``github.com``
        is resolved once and passed explicitly to every read.
        """
        host = snapshot_endpoint = self.authority_endpoint(
            (api_base or "https://github.com") if credential_source is not None else api_base,
        )
        if credential_source is not None and token is not None:
            raise ProviderError("Explicit tokens and renewable observation credentials are exclusive")
        credentials = None
        if credential_source is not None:
            host, endpoint = github_endpoint(host)
            credentials = ObservationCredentials(
                credential_source, provider=self.name, api_base=endpoint, repository=repo,
                max_requests=MAX_SNAPSHOT_REQUESTS,
            )

        def read_env() -> dict[str, str]:
            return self._env(token, host=host) if credentials is None else github_environment(credentials)

        native_read = github_reader(run_cli, credentials)
        proc = native_read(
            [
                "gh", "api", "--hostname", host,
                f"{credentials.api_base if credentials is not None else ''}/repos/{repo}/pulls/{number}",
            ],
            env=read_env(),
            **({"max_stdout_bytes": 1_048_576} if credentials is not None else {}),
        )
        if proc.returncode != 0:
            detail = (proc.stderr.strip() or proc.stdout.strip())
            raise ProviderError(
                f"gh PR #{number} snapshot failed for {repo}: "
                + ("provider read unavailable" if credentials is not None else detail),
                transient=(_gh_detail_is_transient(detail) or credentials is not None
                           and any(code in detail.lower() for code in ("http 401", "http 403"))),
            )
        try:
            pr = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise ProviderError(f"gh returned non-JSON PR payload: {exc}") from exc
        if not isinstance(pr, dict):
            raise ProviderError(f"unexpected gh PR payload for {repo}#{number}")
        if strict_safety:
            labels_raw = pr.get("labels")
            if (
                not isinstance(pr.get("draft"), bool)
                or not isinstance(pr.get("title"), str)
                or not isinstance(labels_raw, list)
                or any(
                    not isinstance(label, dict)
                    or not isinstance(label.get("name"), str)
                    or not label["name"].strip()
                    for label in labels_raw
                )
            ):
                raise ProviderError(
                    f"GitHub mutation safety metadata is incomplete for {repo}#{number}"
                )

        # GitHub computes ``mergeable`` asynchronously and reports it null on a
        # freshly-opened PR; only a real bool is a known state (else None). It
        # reflects **merge conflicts** only -- a policy block (failing required
        # checks/reviews) leaves mergeable True, which is why checks_state and
        # the reviews are read separately.
        mergeable_raw = pr.get("mergeable")
        labels = tuple(
            str(lbl.get("name", ""))
            for lbl in (pr.get("labels") or [])
            if isinstance(lbl, dict) and lbl.get("name")
        )
        head_sha = str((pr.get("head") or {}).get("sha", ""))
        checks = self._checks_report(
            repo, head_sha, token, host=host,
            credential_env=read_env if credentials is not None else None,
            api_base=credentials.api_base if credentials is not None else "",
            native_read=native_read,
        )
        # REST ``state`` is only open|closed; ``merged`` is a separate bool (a
        # merged PR is closed+merged).
        return PRSnapshot(
            pr_state="closed" if str(pr.get("state", "")).lower() == "closed" else "open", endpoint=snapshot_endpoint,
            merged=bool(pr.get("merged", False)),
            head_sha=head_sha,
            base_ref=str((pr.get("base") or {}).get("ref", "")), base_sha=str((pr.get("base") or {}).get("sha") or ""),
            updated_at=str(pr.get("updated_at", "") or ""),
            reviews=self._all_review_objs(
                repo, number, token, host=host,
                credential_env=read_env if credentials is not None else None,
                api_base=credentials.api_base if credentials is not None else "",
                native_read=native_read,
            ),
            author=str((pr.get("user") or {}).get("login", "")),
            mergeable=mergeable_raw if isinstance(mergeable_raw, bool) else None,
            checks_state=checks.state,
            check_failures=checks.failures,
            checks_complete=checks.complete,
            check_failures_omitted=checks.omitted,
            superseded_check_failures=checks.superseded_failures,
            superseded_check_failures_omitted=checks.superseded_failures_omitted,
            labels=labels,
            title=str(pr.get("title", "")),
            draft=bool(pr.get("draft", False)),
        )

    def _all_review_objs(
        self, repo: str, number: int, token: str | None, *,
        host: str = "github.com",
        credential_env: Callable[[], dict[str, str]] | None = None,
        api_base: str = "", native_read: Callable[..., Any] | None = None,
    ) -> tuple[Review, ...]:
        from .github_review_pages import read_reviews
        invoke_cli: Any = native_read or run_cli
        return read_reviews(
            repo, number, host=host, is_transient=_gh_detail_is_transient,
            sanitized_errors=credential_env is not None,
            invoke=lambda argv: invoke_cli(
                github_request(argv, api_base),
                env=credential_env() if credential_env is not None else self._env(token, host=host),
                **({"max_stdout_bytes": 1_048_576} if credential_env is not None else {}),
            ),
        )

    def _combined_checks_state(
        self, repo: str, sha: str, token: str | None, *,
        host: str = "github.com",
    ) -> str:
        """Compatibility state-only view of the observed diagnostic report."""
        return self._checks_report(repo, sha, token, host=host).state

    def _checks_report(
        self, repo: str, sha: str, token: str | None, *, host: str = "github.com",
        credential_env: Callable[[], dict[str, str]] | None = None,
        api_base: str = "", native_read: Callable[..., Any] | None = None,
    ) -> ChecksReport:
        from .github_checks import read_checks
        invoke_cli: Any = native_read or run_cli

        def read(argv: list[str]) -> Any:
            proc = invoke_cli(
                github_request(argv, api_base),
                env=credential_env() if credential_env is not None else self._env(token, host=host),
                **({"max_stdout_bytes": 1_048_576} if credential_env is not None else {}),
            )
            lower = (proc.stderr or proc.stdout or "").lower()
            if credential_env is not None and proc.returncode and ("http 401" in lower or "http 403" in lower):
                raise ObservationCredentialError(
                    "GitHub observation authorization lost", transient=True,
                    details={"http_status": 401 if "http 401" in lower else 403},
                )
            return proc

        return read_checks(
            repo, sha, host=host,
            invoke=read,
            renew_per_page=credential_env is not None,
        )

    def add_label(
        self, repo: str, number: int, label: str, *, api_base: str = "",
        token: str | None = None,
    ) -> str:
        """Not implemented: pr-merge label-apply is gitea-only today."""
        _ = (repo, number, label, api_base, token)
        return f"add_label is not supported for {self.name} provider"

    def list_open_pulls(
        self, repo: str, *, api_base: str = "", token: str | None = None
    ) -> tuple[int, ...]:
        raise ProviderError("Provider 'github' does not support listing open PRs (pr-merge --all is gitea-only today).")

    def list_open_pull_records(
        self, repo: str, *, api_base: str = "", token: str | None = None,
        expected_login: str | None = None,
    ) -> tuple[dict[str, Any], ...]:
        from .repository_inventory import github_open_pulls
        return github_open_pulls(self, repo, api_base=api_base, token=token, expected_login=expected_login)

    def find_pull_by_head(
        self, repo: str, head: str, *, api_base: str = "", token: str | None = None
    ) -> PullResult | None:
        """Resolve a PR by its head branch via ``gh pr list --head`` (all states).

        fleet-flows Phase 2 (#2146): heals a tracked record whose active PR has
        no ``number``. ``gh pr list --head`` scopes to branches in ``repo``
        itself -- correct here, since every branch this facility opens a PR
        from lives in the same repo (no cross-fork PRs). Returns ``None`` when
        no PR (of any state) has that head.
        """
        proc = run_cli(
            [
                "gh", "pr", "list",
                "--repo", repo,
                "--head", head,
                "--state", "all",
                "--json", "number,url,state,headRefOid,baseRefName",
            ],
            env=self._env(token, host=self.authority_endpoint(api_base)),
        )
        if proc.returncode != 0:
            raise ProviderError(
                f"gh pr list --head {head} failed for {repo}: "
                f"{proc.stderr.strip()}"
            )
        try:
            rows = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise ProviderError(f"gh pr list returned non-JSON: {exc}") from exc
        if not isinstance(rows, list) or not rows:
            return None
        data = rows[0]
        state = str(data.get("state", "open")).lower() or "open"
        return PullResult(
            url=str(data.get("url", "")),
            number=int(data.get("number")),
            state=state,
            merged=(state == "merged"),
            head_sha=str(data.get("headRefOid", "")),
            base_ref=str(data.get("baseRefName", "")),
        )

    def request_auto_complete(
        self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
        automerge_label: str = "", squash: bool = True,
        delete_source_branch: bool = True, bypass_policy: bool = False,
        bypass_reason: str = "",
    ) -> str:
        """Request auto-complete by applying the consent label (the GitHub way).

        GitHub's merge mechanism here is the ``automerge_label`` the review gate
        watches (via ``gh pr edit --add-label``); the squash / delete-source /
        bypass options do not apply.
        """
        _ = (squash, delete_source_branch, bypass_policy, bypass_reason)
        enforce_mutation_allowed("request_auto_complete", provider=self.name)
        if not automerge_label:
            return "github: no automerge_label bound to signal merge consent."
        host = self.authority_endpoint(api_base)
        proc = run_cli(
            [
                "gh", "api", "--hostname", host,
                "--method", "POST",
                f"repos/{repo}/issues/{number}/labels",
                "-f", f"labels[]={automerge_label}",
            ],
            env=self._env(token, host=host),
        )
        if proc.returncode != 0:
            return (
                f"gh api label apply failed for {repo}#{number}: "
                f"{proc.stderr.strip() or proc.stdout.strip()}"
            )
        return ""

    def merge_pull(
        self, repo: str, number: int, *, squash: bool = True, admin: bool = False,
        api_base: str = "", token: str | None = None,
        delete_source_branch: bool = True, expected_head_sha: str = "",
        hold_labels: tuple[str, ...] = (), wip_title_prefixes: tuple[str, ...] = (),
    ) -> str:
        """Directly merge PR ``number`` via ``gh pr merge``.

        The ``pr-merge <#> --now`` primitive uses explicit ``--squash`` merging.
        A normal head-pinned merge comes first; configured ``--admin`` fallback
        requires authoritative check verification. ``delete_source_branch`` (default
        ``True``, matching :meth:`request_auto_complete`'s own default) passes
        ``--delete-branch`` so the head branch is cleaned up on merge -- safe
        because ``finalize``/``pr-complete`` verify a merged PR against the
        tracked record's own ``pr.head_sha`` (fetched into the local object
        database when the worktree pushed it), never by requiring the live
        remote branch to still exist; a missing branch at finalize time is an
        explicitly tested, ordinary precondition pass, not a special case this
        caller needs to avoid creating. A repo whose own
        ``delete_branch_on_merge`` setting is already on would delete the
        branch regardless of this flag -- it is set explicitly here so every
        repo this plugin merges into behaves the same way, not only ones that
        happen to have that setting enabled. Targets
        ``authority_endpoint(api_base)`` (via ``GH_HOST``) so the merge always
        runs against the same host ``pr-merge --now``'s live permission gate
        just verified -- never a different ambient host.

        ``expected_head_sha``, when given, is passed as GitHub's own
        ``--match-head-commit``: the merge endpoint itself refuses (rather than
        silently merging) if its view of the PR's head doesn't match. This is
        the authoritative safety net for a confirmed real-world failure mode
        (ThomasMichon/copilot-extensions#4949): the PR object's reported head
        can stay stale for minutes after a push on a cross-fork PR even though
        the underlying branch ref is already correct, and nothing else in this
        call reads the real ref.
        """
        enforce_mutation_allowed("merge_pull", provider=self.name)
        host = self.authority_endpoint(api_base)
        from .github_required_checks import merge_pull
        return merge_pull(
            repo, number, squash=squash, admin=admin,
            delete_source_branch=delete_source_branch, expected_head_sha=expected_head_sha,
            hold_labels=hold_labels, wip_title_prefixes=wip_title_prefixes,
            host=host, invoke=lambda argv: run_cli(argv, env=self._env(token, host=host)),
        )

    def pull_review_exception(
        self, repo: str, number: int, *, expected_head_sha: str,
        hold_labels: tuple[str, ...] = (), wip_title_prefixes: tuple[str, ...] = (),
        api_base: str = "", token: str | None = None,
    ) -> tuple[bool, bool, str]:
        from .github_review_gate import pull_review_exception
        return pull_review_exception(
            self, repo, number, expected_head_sha=expected_head_sha,
            hold_labels=hold_labels, wip_title_prefixes=wip_title_prefixes,
            api_base=api_base, token=token, invoke=run_cli,
        )

    def close_pull(
        self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
        comment: str = "",
    ) -> str:
        """Close PR ``number`` without merging via ``gh pr close``.

        The ``pr-abandon --confirm`` primitive. ``comment``, when given, is
        posted first via ``gh pr comment`` (best-effort: a comment failure
        is folded into the returned message as a warning suffix, but the
        close itself still proceeds and its own success/failure is what the
        return value reports -- a caller must not treat a comment-post
        failure alone as reason to skip closing an already-confirmed
        abandon). Rejects a ``comment`` containing a genuine ``@copilot``
        mention via :func:`reject_copilot_mention`, same as every other
        agent-authored-text path.
        """
        enforce_mutation_allowed("close_pull", provider=self.name)
        host = self.authority_endpoint(api_base)
        warning = ""
        if comment:
            reject_copilot_mention(comment, what="pr-abandon comment")
            comment_proc = run_cli(
                ["gh", "pr", "comment", str(number), "--repo", repo, "--body", comment],
                env=self._env(token, host=host),
            )
            if comment_proc.returncode != 0:
                warning = (
                    " (comment post failed: "
                    f"{(comment_proc.stderr.strip() or comment_proc.stdout.strip())})"
                )
        proc = run_cli(
            ["gh", "pr", "close", str(number), "--repo", repo],
            env=self._env(token, host=host),
        )
        if proc.returncode != 0:
            return (
                f"gh pr close failed for {repo}#{number}: "
                f"{proc.stderr.strip() or proc.stdout.strip()}" + warning
            )
        return warning.strip()

    def enable_auto_merge(
        self, repo: str, number: int, *, squash: bool = True,
        api_base: str = "", token: str | None = None,
        delete_source_branch: bool = True, expected_head_sha: str = "",
    ) -> str:
        """Arm GitHub native auto-merge: ``gh pr merge <n> --squash --auto`` (#225).

        No ``--admin``: auto-merge waits on required checks rather than bypassing
        them. ``delete_source_branch`` (default ``True``) passes
        ``--delete-branch`` so the head branch is cleaned up once the eventual
        merge lands -- see :meth:`merge_pull`'s docstring for why this is safe
        against ``finalize``/``pr-complete``. Returns "" once auto-merge is armed
        (the PR is NOT yet merged), or an error string so the caller falls back
        to an immediate :meth:`merge_pull`.

        ``expected_head_sha``, when given, is passed as ``--match-head-commit``
        -- auto-merge can complete immediately rather than only arming when
        requirements are already satisfied, so this path needs the same
        stale-head protection as :meth:`merge_pull`.
        """
        enforce_mutation_allowed("enable_auto_merge", provider=self.name)
        host = self.authority_endpoint(api_base)
        args = ["gh", "pr", "merge", str(number), "--repo", repo, "--auto"]
        if squash:
            args.append("--squash")
        if delete_source_branch:
            args.append("--delete-branch")
        if expected_head_sha:
            args += ["--match-head-commit", expected_head_sha]
        proc = run_cli(args, env=self._env(token, host=host))
        if proc.returncode != 0:
            return (
                f"gh pr merge --auto failed for {repo}#{number}: "
                f"{proc.stderr.strip() or proc.stdout.strip()}"
            )
        return ""

    #: Maps a repo's abstract ``pr.reviewer`` token to the concrete GitHub
    #: reviewer login ``requested_reviewers`` understands. Only ``"copilot"``
    #: is mapped today; an unmapped token falls to ``_unsupported_review_request``.
    _REVIEWER_BOT_LOGINS = {
        "copilot": "copilot-pull-request-reviewer[bot]",
    }

    def reviewer_login(self, reviewer: str) -> str:
        """Resolve only a configured automated-reviewer binding."""
        return self._REVIEWER_BOT_LOGINS.get((reviewer or "").strip().lower(), "")

    def request_review_target(self, repo: str, number: int, *, reviewer: str = "", api_base: str = "", token: str | None = None) -> dict[str, Any]:
        """Request one explicit active PR through the existing review transport."""
        from . import github_review_request
        req_target: Any = github_review_request.target
        res: dict[str, Any] = req_target(self, repo, number, reviewer=reviewer, api_base=api_base, token=token, run=run_cli)
        return res

    def request_review(
        self, repo: str, number: int, *, reviewer: str = "", api_base: str = "",
        token: str | None = None,
    ) -> ReviewNudgeResult:
        """Request an async Copilot review via ``POST .../requested_reviewers`` (no comment body)."""
        enforce_mutation_allowed("request_review", provider=self.name)
        bot_login = self.reviewer_login(reviewer)
        if not bot_login:
            from .base import _unsupported_review_request
            return _unsupported_review_request(self.name, reviewer)

        from .github_review_request import request
        result, _ = request(self, repo, number, bot_login, api_base=api_base, token=token, run=run_cli)
        return result

    def pull_review_gate(
        self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
    ) -> tuple[bool, bool | None]:
        from .github_review_gate import pull_review_gate
        return pull_review_gate(
            self, repo, number, api_base=api_base, token=token, invoke=run_cli,
        )

    def get_repo_policy(
        self, repo: str, *, default_branch: str = "", api_base: str = "",
        token: str | None = None, retry_transient: bool = False, timeout: float = 120.0,
    ) -> RepoPolicy:
        """Read GitHub repo settings + branch protection into a ``RepoPolicy``."""
        from .read_retry import run_classified_cli
        host = self.authority_endpoint(api_base)
        proc, failure = run_classified_cli(
            ["gh", "api", "--hostname", host, f"repos/{repo}"], operation="gh api repos",
            read_only=retry_transient, env=self._env(token, host=host), timeout=timeout,
            private=(token,), runner=run_cli,
        )
        if failure is not None:
            return RepoPolicy(supported=False, error=failure.one_line("gh api repos"))
        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            return RepoPolicy(supported=False, error=f"non-JSON repo payload: {exc}")

        def _b(key: str) -> bool | None:
            v = data.get(key)
            return bool(v) if isinstance(v, bool) else None

        viewer_permission = _github_viewer_permission(data.get("permissions"))

        req_reviews: int | None = None
        req_checks: bool | None = None
        dismiss_stale_reviews: bool | None = None
        if default_branch:
            pproc = run_cli(
                ["gh", "api", "--hostname", host,
                 f"repos/{repo}/branches/{default_branch}/protection"],
                env=self._env(token, host=host),
            )
            if pproc.returncode == 0:
                try:
                    prot = json.loads(pproc.stdout)
                except json.JSONDecodeError:
                    prot = {}
                if isinstance(prot, dict):
                    rpr = prot.get("required_pull_request_reviews")
                    if isinstance(rpr, dict):
                        cnt = rpr.get("required_approving_review_count")
                        req_reviews = int(cnt) if isinstance(cnt, int) else 0
                        dsr = rpr.get("dismiss_stale_reviews")
                        if isinstance(dsr, bool):
                            dismiss_stale_reviews = dsr
                    elif rpr is None:
                        # Protection exists but required-review protection is
                        # disabled -> no review rule to dismiss anything.
                        req_reviews, dismiss_stale_reviews = 0, False
                    rsc = prot.get("required_status_checks")
                    req_checks = bool(rsc)
            elif "Not Found" in (pproc.stderr + pproc.stdout):
                # No protection configured on the default branch -> nothing gates.
                req_reviews, req_checks = 0, False
                dismiss_stale_reviews = False

        return RepoPolicy(
            supported=True,
            allow_squash=_b("allow_squash_merge"),
            allow_merge_commit=_b("allow_merge_commit"),
            allow_rebase=_b("allow_rebase_merge"),
            allow_auto_merge=_b("allow_auto_merge"),
            delete_branch_on_merge=_b("delete_branch_on_merge"),
            required_approving_reviews=req_reviews,
            has_required_status_checks=req_checks,
            dismiss_stale_reviews=dismiss_stale_reviews,
            viewer_permission=viewer_permission,
        )

    def head_contained_in_base(
        self, repo: str, base: str, head_sha: str, *, api_base: str = "",
        token: str | None = None,
    ) -> bool | None:
        """Not implemented: the zombie-PR containment probe is Gitea-only today."""
        _ = (repo, base, head_sha, api_base, token)
        return None

    def resolve_fork_owner(
        self, *, api_base: str = "", token: str | None = None,
    ) -> str | None:
        """Read-only ``gh api user`` half of :meth:`ensure_fork`; ``api_base``
        pins the host like every other call (:meth:`authority_endpoint`)."""
        host = self.authority_endpoint(api_base)
        who = run_cli(
            ["gh", "api", "--hostname", host, "user", "--jq", ".login"],
            env=self._env(token, host=host),
        )
        if who.returncode != 0:
            return None
        return who.stdout.strip() or None

    def ensure_fork(
        self, repo: str, *, api_base: str = "", token: str | None = None,
    ) -> tuple[str, str] | None:
        """Create (or read) the caller's fork via ``POST /repos/<repo>/forks``."""
        enforce_mutation_allowed("ensure_fork", provider="github")
        owner = self.resolve_fork_owner(api_base=api_base, token=token)
        if not owner:
            return None
        host = self.authority_endpoint(api_base)
        proc = run_cli(
            ["gh", "api", "--hostname", host, "-X", "POST", f"repos/{repo}/forks"],
            env=self._env(token, host=host),
        )
        if proc.returncode != 0:
            return None
        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict):
            return None
        clone_url = data.get("clone_url") or data.get("ssh_url") or ""
        if not isinstance(clone_url, str) or not clone_url:
            return None
        # The GET and this POST are separate calls; a concurrent ambient
        # account switch between them can create the fork under a
        # DIFFERENT login. Trust the POST response's own owner.login and
        # fail closed on any mismatch/missing value.
        resp_owner = data.get("owner")
        resp_login = resp_owner.get("login") if isinstance(resp_owner, dict) else None
        if not isinstance(resp_login, str) or not resp_login:
            return None
        if resp_login.casefold() != owner.casefold():
            return None
        return (resp_login, clone_url)

    _THREADS_QUERY = (
        "query($owner:String!,$name:String!,$number:Int!){"
        "repository(owner:$owner,name:$name){pullRequest(number:$number){"
        "reviewThreads(first:100){nodes{id isResolved isOutdated "
        "path comments(first:50){nodes{author{login} body}}}}}}}"
    )

    @staticmethod
    def _split_owner_name(repo: str) -> tuple[str, str]:
        if "/" not in repo:
            raise ProviderError(f"GitHub repo must be 'owner/name', got '{repo}'.")
        owner, name = repo.split("/", 1)
        return owner, name

    def _graphql(
        self, query: str, token: str | None, *, host: str = "", **fields: Any
    ) -> tuple[dict[str, Any], str]:
        if self._report_capture is not None:
            if query != self._THREADS_QUERY:
                raise ProviderError("scoped report transport only supports thread reads")
            from . import github_report_capture
            cap_threads: Any = github_report_capture.threads
            captured, cap_err = cap_threads(self._report_capture, query, fields)
            return (dict(captured) if isinstance(captured, dict) else {}), str(cap_err)
        args = ["gh", "api", "graphql", *(("--hostname", host) if host else ()), "-f", f"query={query}"]
        for k, v in fields.items():
            # -F coerces ints/bools; string node ids also pass fine via -F.
            args += ["-F", f"{k}={v}"]
        proc = run_cli(args, env=self._env(token, host=host))
        if proc.returncode != 0:
            return {}, (proc.stderr.strip() or proc.stdout.strip())
        try:
            return json.loads(proc.stdout or "{}"), ""
        except json.JSONDecodeError as exc:
            return {}, f"bad GraphQL JSON: {exc}"

    def get_bar_snapshot(self, repo: str, number: int, *, api_base: str = "", token: str | None = None) -> BarSnapshot:
        from .github_bar import read_bar  # every list paged to its end, fail closed (pr bar)
        return read_bar(repo, number, host=self.authority_endpoint(api_base), token=token)

    def get_comment_threads(
        self, repo: str, number: int, *, api_base: str = "", token: str | None = None
    ) -> ThreadsResult:
        """List PR review threads via GraphQL (GitHub's irritating detail). Thread ids are
        opaque node ids, so ``CommentThread.id`` is a display index; :meth:`resolve_threads`
        re-fetches node ids (it resolves all active threads, not by index).
        """
        owner, name = self._split_owner_name(repo)
        data, err = self._graphql(
            self._THREADS_QUERY, token, host=self.authority_endpoint(api_base),
            owner=owner, name=name, number=number,
        )
        if err:
            return ThreadsResult(supported=True, error=f"gh graphql threads: {err}")
        nodes = (
            data.get("data", {}).get("repository", {}).get("pullRequest", {})
            .get("reviewThreads", {}).get("nodes", [])
        )
        threads: list[CommentThread] = []
        for i, t in enumerate(nodes):
            if not isinstance(t, dict):
                continue
            comments = tuple(
                Comment(
                    author=str((c.get("author") or {}).get("login", "")),
                    content=str(c.get("body", "")).strip(),
                )
                for c in (t.get("comments", {}) or {}).get("nodes", [])
                if isinstance(c, dict) and str(c.get("body", "")).strip()
            )
            if not comments:
                continue
            if t.get("isResolved"):
                status = "resolved"
            elif t.get("isOutdated"):
                status = "outdated"
            else:
                status = "active"
            threads.append(
                CommentThread(
                    id=i + 1, status=status,
                    file_path=str(t.get("path", "") or ""), comments=comments,
                )
            )
        return ThreadsResult(threads=tuple(threads))

    _RESOLVE_MUTATION = (
        "mutation($id:ID!){resolveReviewThread(input:{threadId:$id})"
        "{thread{isResolved}}}"
    )

    def resolve_threads(
        self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
        thread_ids: tuple[int, ...] = (),
    ) -> str:
        """Resolve all active review threads via GraphQL (opaque node IDs)."""
        enforce_mutation_allowed("resolve_threads", provider=self.name)
        _ = thread_ids
        host = self.authority_endpoint(api_base)
        owner, name = self._split_owner_name(repo)
        data, err = self._graphql(
            self._THREADS_QUERY, token, host=host, owner=owner, name=name, number=number
        )
        if err:
            return f"gh graphql threads: {err}"
        nodes = (
            data.get("data", {}).get("repository", {}).get("pullRequest", {})
            .get("reviewThreads", {}).get("nodes", [])
        )
        errors: list[str] = []
        for t in nodes:
            if not isinstance(t, dict) or t.get("isResolved") or not t.get("id"):
                continue
            _res, merr = self._graphql(self._RESOLVE_MUTATION, token, host=host, id=t["id"])
            if merr:
                errors.append(merr)
        return "; ".join(errors)

    def get_diff(
        self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
        preserve_line_endings: bool = False,
    ) -> PRDiff:
        """Return the PR's current unified diff via ``gh pr diff``."""
        if self._report_capture is not None:
            from . import github_report_capture
            cap_diff: Any = github_report_capture.diff
            res: PRDiff = cap_diff(self._report_capture, repo, number)
            return res
        try:
            if api_base:
                configured = api_base.strip()
                parsed = urlparse(configured if "://" in configured else "//" + configured)
                if (
                    not parsed.hostname or parsed.username or parsed.password
                    or parsed.scheme not in ("", "http", "https")
                    or any(character.isspace() for character in parsed.netloc)
                ):
                    raise ValueError("invalid configured endpoint")
            host = self.authority_endpoint(api_base)
        except ValueError:
            return PRDiff(supported=False, error="GitHub diff endpoint is invalid")
        env = self._env(token, host=host)
        if token:
            env.update({name: token for name in (
                "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
            )})
        proc = run_cli(
            ["gh", "pr", "diff", str(number), "--repo", repo],
            env=env, preserve_line_endings=preserve_line_endings,
        )
        if proc.returncode != 0:
            return PRDiff(
                supported=True,
                error=f"gh pr diff #{number} failed for {repo}: "
                      f"{proc.stderr.strip() or proc.stdout.strip()}",
            )
        return PRDiff(diff=proc.stdout)

    def post_comment(
        self, repo: str, number: int, body: str, *, api_base: str = "",
        token: str | None = None,
    ) -> str:
        """Post a general PR comment via ``gh pr comment``."""
        enforce_mutation_allowed("post_comment", provider=self.name)
        reject_copilot_mention(body)
        proc = run_cli(
            ["gh", "pr", "comment", str(number), "--repo", repo, "--body", body],
            env=self._env(token, host=self.authority_endpoint(api_base)),
        )
        if proc.returncode != 0:
            return (
                f"gh pr comment #{number} failed for {repo}: "
                f"{proc.stderr.strip() or proc.stdout.strip()}"
            )
        return ""

    _REVIEW_EVENT_FLAGS = {
        "APPROVED": "--approve",
        "CHANGES_REQUESTED": "--request-changes",
        "COMMENTED": "--comment",
    }

    def submit_review(
        self, repo: str, number: int, *, event: str, body: str = "",
        api_base: str = "", token: str | None = None,
    ) -> str:
        """Publish a review verdict via ``gh pr review``."""
        enforce_mutation_allowed("submit_review", provider=self.name)
        flag = self._REVIEW_EVENT_FLAGS.get(event.upper())
        if flag is None:
            return (
                f"gh: unknown review event {event!r} (expected one of "
                f"{tuple(self._REVIEW_EVENT_FLAGS)})."
            )
        if body:
            reject_copilot_mention(body, what="review")
        args = ["gh", "pr", "review", str(number), "--repo", repo, flag]
        if body:
            args += ["--body", body]
        proc = run_cli(args, env=self._env(token, host=self.authority_endpoint(api_base)))
        if proc.returncode != 0:
            return (
                f"gh pr review #{number} failed for {repo}: "
                f"{proc.stderr.strip() or proc.stdout.strip()}"
            )
        return ""
