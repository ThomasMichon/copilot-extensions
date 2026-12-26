"""Pull-request provider plugins -- the interface and shared helpers.

A *provider* owns one job: "create the PR on the hosting service and return
its ``{url, number}``".  Transport is the provider's own CLI (``gh`` for
GitHub, ``az`` for Azure DevOps) or ``curl`` against the REST API (Gitea has
no installed CLI) -- deliberately **no Python HTTP dependency** is added to
the plugin.  The provider is selected per-repo by the existing ``provider``
config value (``gitea`` / ``github`` / ``azure-devops``).

Credentials resolve, in order: ``pr.token_command`` (a shell command that
prints a token -- how the multi-machine system points at its vault), then ``pr.token_env``
(an env-var name); GitHub additionally falls back to ``gh`` auth.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypedDict, cast, runtime_checkable

from agent_procutil import no_window_kwargs

from .diagnostics import stderr_tail

if TYPE_CHECKING:
    from ..pr_bar import Snapshot
    from ..pr_contract import PRDiff, PRSnapshot, RepoPolicy, ReviewNudgeResult, ThreadsResult


class _BinaryCapture(TypedDict):
    input: bytes | None


class _TextCapture(TypedDict):
    text: Literal[True]
    encoding: str
    errors: str
    input: str | None


class _RunBounded(Protocol):
    def __call__(
        self, argv: list[str], sanitized: list[str], *, env: dict[str, str],
        input_text: str | None, timeout: float, max_stdout_bytes: int,
        max_stderr_bytes: int,
    ) -> subprocess.CompletedProcess[str]: ...


#: Canonical review-verdict vocabulary a caller passes to
#: :meth:`PRProvider.submit_review` -- matches the same ``Review.state`` /
#: ``PRState.verdict`` vocabulary used elsewhere in the contract
#: (``APPROVED`` / ``CHANGES_REQUESTED``), plus ``COMMENTED`` for a
#: non-blocking review that carries no verdict.
REVIEW_EVENTS: tuple[str, ...] = ("APPROVED", "CHANGES_REQUESTED", "COMMENTED")


#: Matches a genuine ``@copilot`` mention (asking GitHub's Copilot cloud
#: coding agent to act) but not a longer real handle like
#: ``@copilot-extensions`` (excludes anything continued by a word char or
#: hyphen). On GitHub, submitter-authored ``@copilot`` in a PR/issue
#: comment or review does not nudge the review bot -- it delegates to the
#: separate cloud coding agent, which pushes its own unreviewed commits to
#: the PR branch. Asking that agent to act as the PR's own submitter is bad
#: etiquette regardless of hook enforcement, so provider comment/review
#: paths reject it directly rather than relying solely on the shell-level
#: preToolUse guard (which cannot see text posted via a provider's own
#: internal transport call).
COPILOT_MENTION_RE = re.compile(r"@copilot(?![\w-])", re.I)


def reject_copilot_mention(body: str, *, what: str = "comment") -> None:
    """Raise ``ProviderError`` if ``body`` contains a genuine ``@copilot`` mention.

    Called by any provider operation that publishes agent-authored text
    (comment, review, reply) before it reaches the hosting service's
    transport, so the block holds regardless of whether a shell-level hook
    also inspects the invoking command.
    """
    if COPILOT_MENTION_RE.search(body):
        raise ProviderError(
            f"refusing to publish a {what} containing '@copilot': mentioning "
            "the Copilot cloud coding agent as a PR/issue submitter invokes "
            "it to push its own unreviewed commits, not a review request. "
            "Remove the mention (or use plain text describing the request) "
            "and try again."
        )


class ProviderError(RuntimeError):
    """A provider failed to create or query a pull request.

    ``transient`` distinguishes a retryable hiccup (network blip, timeout, 5xx,
    429/408, or a curl-level failure) from a **permanent** failure (bad/expired
    token, wrong repo or PR, malformed response).  A polling caller (``pr-watch``)
    retries transient errors until its timeout but lets permanent ones propagate
    so it fails fast instead of hanging the full timeout on a guaranteed failure.
    Defaults to ``False`` (permanent) so existing raise sites are unchanged.
    """

    def __init__(
        self, message: str, *, transient: bool = False,
        error_kind: str = "", details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.transient = transient
        self.error_kind = error_kind
        self.details: dict[str, Any] = dict(details) if details else {}


@dataclass
class PRScope:
    """Inputs for opening a pull request (built from create_pr's push step)."""

    repo: str                       # target "owner/name"
    head: str                       # the pushed feature branch
    base: str                       # the base (default) branch
    title: str
    body: str = ""
    api_base: str = ""              # provider endpoint (self-hosted gitea / ADO org)
    labels: tuple[str, ...] = ()
    draft: bool = False             # open as a draft (not-yet-ready-for-review)


@dataclass
class PullResult:
    """The created/queried pull request."""

    url: str = ""
    number: int | None = None
    state: str = "open"
    merged: bool = False
    """True when the PR has been merged (its content is on the base branch).

    Distinct from ``state``: a squash-merged PR reports ``state="closed"`` on
    some providers, so ``merged`` is the authoritative "did the work land"
    signal for prune-safety reconciliation.
    """
    head_sha: str = ""
    """The PR head commit SHA (when the provider reports it) -- lets a reconcile
    check whether the head is already contained in the base (a zombie
    open-but-merged PR, #1375/#1703)."""
    base_ref: str = ""
    """The PR base (target) branch ref, e.g. ``master``."""
    head_ref: str = ""
    head_url: str = ""
    """Provider-observed source ref/repository, for destination-bound recovery."""
    observed_at: str = ""
    """Provider-server timestamp captured while observing ``head_sha``."""
    label_error: str = ""
    """Non-empty when the PR opened but one or more configured labels could not
    be applied (lookup/attach failure, or a label absent from the repo).

    The PR creation itself still succeeded -- label trouble is non-fatal -- but
    this is surfaced (as ``pr_label_error`` on create_pr's result) instead of
    being silently swallowed, so a dropped ``auto-merge`` / ``source:<machine>``
    label is visible rather than mysterious.
    """
    draft: bool | None = None
    """Provider-observed native draft state, or None when not reported."""
    target_project: str = ""
    target_project_id: str = ""
    target_repository: str = ""
    target_repository_id: str = ""
    opening_attribution_absent: bool | None = None
    """Provider-reported project/repository names and IDs the response names,
    when reported (Azure DevOps reads a PR by organization and number alone)."""
@runtime_checkable
class PRProvider(Protocol):
    """Protocol every PR provider implements."""

    name: str

    def create_pull(self, scope: PRScope, *, token: str | None = None) -> PullResult:
        """Open a PR for ``scope`` and return its url/number."""
        ...

    def get_pull(
        self, repo: str, number: int, *, api_base: str = "", token: str | None = None
    ) -> PullResult:
        """Look up an existing PR by number (best-effort; may be unsupported)."""
        ...

    def observe_head(
        self, repo: str, number: int, *, api_base: str = "", token: str | None = None
    ) -> PullResult:
        """Observe the exact PR head with a timestamp from the provider clock."""
        ...

    def authority_endpoint(self, api_base: str = "") -> str:
        """Canonical provider endpoint that scopes review authority."""
        ...

    def publish_source_marker(
        self,
        repo: str,
        number: int,
        marker: str,
        *,
        api_base: str = "",
        token: str | None = None,
    ) -> str:
        """Publish a managed source-attribution PR comment; "" on success."""
        ...

    def remove_label(
        self, repo: str, number: int, label: str, *, api_base: str = "",
        token: str | None = None,
    ) -> str:
        """Remove ``label`` from an existing PR; return "" on success."""
        ...

    def mark_ready(
        self, repo: str, number: int, *, api_base: str = "",
        token: str | None = None, title: str = "",
        wip_title_prefixes: tuple[str, ...] = (),
    ) -> str:
        """Move a PR out of draft (draft -> ready-for-review); "" on success.

        The un-draft primitive behind ``pr-ready``.  *How* a provider un-drafts
        is an implementation detail:

        - **gitea** has no native draft flag (<= 1.26): a draft is a WIP title
          prefix, so this strips the prefix by editing the title.  ``title`` (the
          current PR title, if the caller already read it) and
          ``wip_title_prefixes`` (the repo binding) let it strip without a
          re-fetch; with ``title`` empty it reads the title itself.
        - **github** has native drafts: this runs ``gh pr ready``.
        - **azure-devops** has no draft concept exposed here (unsupported).

        Returns "" on success, or a human-readable error string -- including when
        the PR is **not** a draft (so ``pr-ready`` errors rather than reporting a
        false success on a no-op).
        """
        ...

    def get_snapshot(
        self, repo: str, number: int, *, api_base: str = "", token: str | None = None
    ) -> PRSnapshot:
        """Fetch a full :class:`~agent_worktrees.pr_contract.PRSnapshot`.

        The review/mergeability/lifecycle view the ``pr-watch`` and ``pr-status``
        verbs diff and classify.  Distinct from :meth:`get_pull` (which returns
        only url/number/state/merged): a snapshot also carries reviews, the
        mergeable flag, author, head sha, labels, title, and draft.  A provider
        that cannot supply it raises :class:`ProviderError` (the base default),
        so ``pr-watch`` fails fast on an unsupported backend rather than hanging.
        """
        ...

    def add_label(
        self, repo: str, number: int, label: str, *, api_base: str = "",
        token: str | None = None,
    ) -> str:
        """Attach ``label`` to an existing PR; return "" on success.

        A label-apply primitive.  On the label-based providers (gitea/github)
        it is the mechanism behind :meth:`request_auto_complete`; on Azure DevOps
        auto-complete is native and does not go through a label.
        """
        ...

    def merge_pull(
        self, repo: str, number: int, *, squash: bool = True, admin: bool = False,
        api_base: str = "", token: str | None = None,
        delete_source_branch: bool = True, expected_head_sha: str = "",
    ) -> str:
        """Directly merge a PR **now** (the submitter-direct merge primitive).

        The mechanism behind ``pr-merge <#> --now``: a first-class, provider-generic
        "merge this PR" for a **submitter-direct** repo, so an agent never has to
        fall back to a raw provider CLI. Distinct from
        :meth:`request_auto_complete`, which signals *consent* and lets a review
        gate merge later; ``merge_pull`` performs the merge itself.

        - **github** runs ``gh pr merge <n> --squash``. ``admin=True`` permits
          only the provider-verified missing-CODEOWNER-approval fallback; it
          does not follow from non-blocking review mode. ``delete_source_branch``
          (default ``True``, matching :meth:`request_auto_complete`) passes
          ``--delete-branch``: safe because ``finalize``/``pr-complete`` verify a
          merged PR against the tracked record's own ``pr.head_sha``, never by
          requiring the live remote branch to still exist.
          When ``expected_head_sha`` is given, passes it as
          ``--match-head-commit`` so GitHub's own merge endpoint refuses rather
          than silently merging if its view of the PR's head has not caught up
          with a just-pushed commit (ThomasMichon/copilot-extensions#4949: the
          PR object's reported head can lag the real branch ref by minutes on a
          cross-fork PR, and a bare ``gh pr merge <n>`` has no way to know).
        - **gitea / azure-devops** are unsupported today (return a message);
          ``expected_head_sha`` is accepted but has no effect there.

        Returns "" on success, or a human-readable error string. ``--now`` is only
        offered where the repo's flow profile is ``pr-self-merge``; other profiles
        refuse with a reminder before ever calling this.
        """
        ...


    def close_pull(
        self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
        comment: str = "",
    ) -> str:
        """Close PR ``number`` WITHOUT merging -- the ``pr-abandon`` primitive.

        Distinct from :meth:`merge_pull`: this is the explicit, attributed
        "this PR is genuinely superseded/abandoned, close it unmerged" action
        behind ``pr-abandon --confirm`` (see the `pr-abandon-flow` effort,
        #4411's pragmatic follow-up). ``comment``, when given, is posted on
        the PR before closing (best-effort: a comment failure must never
        block the close itself -- callers should treat a non-empty
        ``comment`` post failure as a warning, not a reason to skip closing).

        Returns "" on success, or a human-readable error string.
        """
        ...

    def request_auto_complete(
        self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
        automerge_label: str = "", squash: bool = True,
        delete_source_branch: bool = True, bypass_policy: bool = False,
        bypass_reason: str = "",
    ) -> str:
        """Request that the PR **auto-complete** (merge when the gate is satisfied).

        The first-class "signal merge consent" primitive behind ``pr-merge``.
        *How* a provider honors it is an implementation detail:

        - **gitea / github** apply the configured ``automerge_label`` -- the
          review gate watches the label and merges. (The ``squash`` /
          ``delete_source_branch`` / ``bypass_*`` options do not apply.)
        - **Azure DevOps** sets native auto-complete on the PR (``--auto-complete``
          with the given squash / delete-source-branch / policy-bypass options);
          there is no label.

        Returns "" on success, or a human-readable error string.
        """
        ...

    def enable_auto_merge(
        self, repo: str, number: int, *, squash: bool = True,
        api_base: str = "", token: str | None = None,
        delete_source_branch: bool = True, expected_head_sha: str = "",
    ) -> str:
        """Enable the provider's **native CI-gated auto-merge** on a PR (#225).

        The mechanism behind ``pr-merge --now`` when the repo policy sets
        ``prefer_auto_merge`` (the default): rather than merging immediately,
        request the provider's native auto-merge so the PR merges on its own once
        required checks pass -- letting an agent stop watching attentively.

        - **github** runs ``gh pr merge <n> --squash --auto`` (no ``--admin``: it
          must wait on the checks, not bypass them). ``delete_source_branch``
          (default ``True``) passes ``--delete-branch``, same safety reasoning as
          :meth:`merge_pull`.
          ``expected_head_sha``, like :meth:`merge_pull`'s, is passed as
          ``--match-head-commit``: since auto-merge (the default,
          ``prefer_auto_merge=True``) can complete immediately rather than
          only arm, it must enforce the same expected-head check as the
          direct merge path.
        - **gitea / azure-devops** are unsupported here today (they merge via
          their own consent/auto-complete flow); they return a message so the
          caller falls back to a direct merge.

        Returns "" on success (auto-merge is now armed -- the PR is NOT yet
        merged), or a human-readable error string (so the caller falls back to an
        immediate :meth:`merge_pull`).
        """
        ...

    def get_repo_policy(
        self, repo: str, *, default_branch: str = "", api_base: str = "",
        token: str | None = None,
    ) -> RepoPolicy:
        """Read a repo's live PR-relevant settings (#225) as a ``RepoPolicy``.

        The adopt-time research primitive: inspect the provider's ACTUAL settings
        (allowed merge methods, native auto-merge availability, delete-branch-on-
        merge, required approving reviews, required status checks) so ``register``
        / ``pr-research`` can prepare the config policy matrix to match reality.
        It also carries ``viewer_permission`` -- the acting identity's own live
        permission level, read from the same call -- the primitive behind
        :func:`actor_viewer_permission` and ``pr-merge --now``'s live
        merge-authority gate.

        - **github** reads ``gh api repos/<repo>`` + the default branch's
          protection.
        - **gitea** reads ``GET /repos/<repo>`` (merge-method settings +
          ``viewer_permission``); it needs a token (no ambient CLI auth like
          `gh`) and does not read branch protection (those fields stay
          ``None``).
        - **azure-devops** is unsupported today (returns a
          ``RepoPolicy(supported=False)``).

        Never raises: a failed read yields ``RepoPolicy(supported=False, error=...)``.
        """
        ...

    def head_contained_in_base(
        self, repo: str, base: str, head_sha: str, *, api_base: str = "",
        token: str | None = None,
    ) -> bool | None:
        """Is ``head_sha`` already contained in ``base`` (i.e. its content merged)?

        The zombie-PR self-heal probe (#1375/#1703): a PR whose merge *content*
        landed on the default branch but whose PR object was never flipped
        (Gitea merge non-atomic under load / an AI-reviewer squash that didn't close
        the object) lingers ``state=open`` and shows as an open PR in the Picker.
        A head that is 0 commits *ahead* of the base means the base already
        contains it -- the PR is effectively merged and can be reconciled to a
        terminal state.

        - **gitea** compares ``base...head`` and returns True when head is 0
          commits ahead.
        - other providers are unsupported (return ``None``).

        Returns True (contained), False (still ahead), or ``None`` (unknown /
        unsupported / read failed) -- so a caller only self-heals on a definite
        True and otherwise leaves the state untouched.
        """
        ...

    def ensure_fork(
        self, repo: str, *, api_base: str = "", token: str | None = None,
    ) -> tuple[str, str] | None:
        """Ensure the caller has a personal fork of ``repo``; return
        ``(owner, clone_url)`` on success, or ``None`` on any failure.

        The role-aware fork-PR flow's fork-bootstrap primitive (see
        ``efforts/active/role-aware-fork-pr-flow``): idempotent -- calling it
        when a fork already exists returns that fork's ``(owner, clone_url)``
        unchanged, never creates a duplicate. ``create-pr`` uses the returned
        ``clone_url`` to point a local git remote at the fork (see
        ``git_ops.ensure_remote``) and the returned ``owner`` to build the
        ``<owner>:<branch>`` PR head. ``api_base`` pins a GitHub Enterprise
        host exactly like every other provider call (:meth:`authority_endpoint`).

        - **github** creates (or reads) the fork via the REST API.
        - other providers are unsupported (return ``None``) -- fork-mode is
          GitHub-only today.

        Never raises: an unsupported provider, a failed API call, or a
        malformed response all collapse to ``None``.
        """
        ...

    def resolve_fork_owner(
        self, *, api_base: str = "", token: str | None = None,
    ) -> str | None:
        """Non-mutating resolution of the login a fork would be created
        under -- WITHOUT creating/verifying anything (unlike
        :meth:`ensure_fork`, which both resolves this and issues a mutating
        POST to create/read the fork). Lets a caller validate an expected
        owner (e.g. a durable pre-approval) BEFORE any mutating side effect
        runs, rather than discovering a stale/typo'd owner only after the
        fork was already created and the local remote repointed. ``api_base``
        pins the host exactly like :meth:`ensure_fork`.

        - **github** resolves it via ``gh api user`` (a read-only call).
        - other providers are unsupported (return ``None``) -- fork-mode is
          GitHub-only today; a caller falls back to the mutating
          :meth:`ensure_fork` path in that case, which surfaces the same
          auth/provider failure there instead.

        Never raises: unsupported provider or a failed API call both
        collapse to ``None``.
        """
        ...

    def get_bar_snapshot(
        self, repo: str, number: int, *, api_base: str = "", token: str | None = None
    ) -> "Snapshot":
        """One fail-closed read of everything ``pr bar`` evaluates (``pr_bar.Snapshot``):
        every list paged to its end, unreadable parts named in ``errors``; never raises.
        A provider that can't read it returns ``pr_bar.unsupported(...)`` (all unknown)."""
        ...

    def get_comment_threads(
        self, repo: str, number: int, *, api_base: str = "", token: str | None = None
    ) -> ThreadsResult:
        """Return the PR's review comment threads (first-class across providers).

        ``ThreadsResult.supported`` is False when the provider cannot read them.
        """
        ...

    def resolve_threads(
        self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
        thread_ids: tuple[int, ...] = (),
    ) -> str:
        """Mark active threads resolved (all active, or the given ``thread_ids``).

        Returns "" on success, or a human-readable error string.
        """
        ...

    def list_open_pulls(
        self, repo: str, *, api_base: str = "", token: str | None = None
    ) -> tuple[int, ...]:
        """Return the numbers of every open PR on ``repo`` (for the sweep mode)."""
        ...

    def find_pull_by_head(
        self, repo: str, head: str, *, api_base: str = "", token: str | None = None
    ) -> PullResult | None:
        """Look up a PR by its head (source) branch name.

        The fleet-flows Phase 2 healing path (#2146): a tracked record whose
        active PR has no ``number`` (the local record never observed the PR
        object -- e.g. an interrupted ``create_pr``) can't be reconciled by
        :func:`PRProvider.get_pull` alone. This resolves the PR by the branch
        that *is* known (``pr_ops.feature_branch_name`` -- deterministic per
        worktree), across every state (open/closed/merged) so a since-merged
        PR heals too. Returns ``None`` when no PR exists for that head, or the
        provider can't search by head (best-effort; never guesses).
        """
        ...

    def request_review(
        self, repo: str, number: int, *, reviewer: str = "", api_base: str = "",
        token: str | None = None,
    ) -> ReviewNudgeResult:
        """Ask this provider's bound automated reviewer to (re-)review the PR.

        The ``pr-nudge`` primitive. ``reviewer`` is the repo's configured
        ``pr.reviewer`` token (e.g. ``"copilot"`` -- see ``PRConfig.reviewer``);
        the provider maps it to a concrete reviewer identity and issues
        whatever request/re-request call that identity supports. Returns
        ``supported=False`` (never raises) when this provider/repo has no
        automated reviewer bound at all, or when ``reviewer`` names one this
        provider doesn't recognize.
        """
        ...

    def get_diff(
        self, repo: str, number: int, *, api_base: str = "", token: str | None = None,
        preserve_line_endings: bool = False,
    ) -> PRDiff:
        """Return the PR's current unified diff (the reviewer-side "read the
        current diff and surrounding context" primitive).

        ``PRDiff.supported`` is False when a provider cannot produce a unified
        diff text -- callers treat that as "no diff available", never as "the
        PR has no changes".
        ``preserve_line_endings`` selects strict UTF-8 byte-preserving capture
        for explicit reads; its default retains legacy CLI text normalization.
        """
        ...

    def post_comment(
        self, repo: str, number: int, body: str, *, api_base: str = "",
        token: str | None = None,
    ) -> str:
        """Post a general (non-review) comment on the PR; "" on success.

        The reviewer-side "post a comment" primitive -- distinct from
        :meth:`publish_source_marker` (a specific managed attribution
        comment): this posts arbitrary caller-supplied text, so every
        implementation must call :func:`reject_copilot_mention` on ``body``
        before publishing.
        """
        ...

    def submit_review(
        self, repo: str, number: int, *, event: str, body: str = "",
        api_base: str = "", token: str | None = None,
    ) -> str:
        """Publish a review verdict on the PR; "" on success.

        The reviewer-side "publish a verdict" primitive. ``event`` is one of
        :data:`REVIEW_EVENTS` (``"APPROVED"`` / ``"CHANGES_REQUESTED"`` /
        ``"COMMENTED"``); each provider maps it to its own native vocabulary.
        ``body`` is the review's summary text (optional for ``APPROVED``,
        conventionally expected for ``CHANGES_REQUESTED``/``COMMENTED``) and,
        when non-empty, must pass :func:`reject_copilot_mention` before
        publishing, same as every other agent-authored-text operation.

        Returns "" on success, or a human-readable error string.
        """
        ...


def _unsupported_diff(name: str) -> PRDiff:
    from ..pr_contract import PRDiff as _PD

    return _PD(
        supported=False,
        error=f"Provider '{name}' does not support reading a unified diff.",
    )


def _unsupported_snapshot(name: str) -> PRSnapshot:
    raise ProviderError(
        f"Provider '{name}' does not support snapshot reads (pr-watch/pr-status "
        "need a provider with get_snapshot; only 'gitea' implements it today)."
    )


def _unsupported_threads(name: str) -> ThreadsResult:
    from ..pr_contract import ThreadsResult as _TR

    return _TR(
        supported=False,
        error=f"Provider '{name}' does not support comment-thread reads.",
    )


def _unsupported_merge(name: str) -> str:
    """The default ``merge_pull`` result for a provider that cannot self-merge."""
    return (
        f"Provider '{name}' does not support a direct merge (pr-merge --now is "
        "GitHub-only today; gitea/azure-devops merge via their own flow)."
    )


def _unsupported_close(name: str) -> str:
    """The default ``close_pull`` result for a provider without a close primitive yet."""
    return (
        f"Provider '{name}' does not support closing a PR here yet (pr-abandon "
        "is GitHub-only today; close the PR through its own hosting UI/CLI)."
    )


def _unsupported_auto_merge(name: str) -> str:
    """The default ``enable_auto_merge`` result for a provider without native,
    CLI-drivable auto-merge (so the caller falls back to a direct merge)."""
    return (
        f"Provider '{name}' does not support native auto-merge here (GitHub-only "
        "today; gitea/azure-devops use their own consent/auto-complete flow)."
    )


def _unsupported_repo_policy(name: str) -> RepoPolicy:
    """The default ``get_repo_policy`` for a provider that can't read settings."""
    from ..pr_contract import RepoPolicy

    return RepoPolicy(
        supported=False,
        error=(f"Provider '{name}' does not support settings reads (adopt-time "
               "research is github/gitea only today)."),
    )


def _unsupported_review_request(name: str, reviewer: str) -> ReviewNudgeResult:
    """The default ``request_review`` for a provider with no bound automated
    reviewer (unconfigured ``pr.reviewer``, or one this provider doesn't map)."""
    from ..pr_contract import ReviewNudgeResult as _RNR

    if reviewer:
        detail = (
            f"Provider '{name}' has no automated-reviewer binding for "
            f"pr.reviewer={reviewer!r} (nothing to nudge)."
        )
    else:
        detail = f"Repo has no pr.reviewer configured on provider '{name}' (nothing to nudge)."
    return _RNR(supported=False, reviewer=reviewer, detail=detail)


def actor_viewer_permission(
    provider: PRProvider, repo: str, *, api_base: str = "", token: str | None = None,
) -> str:
    """Live, per-identity merge-authority read: "what CAN the acting identity
    do on this repo right now?" -- the general-comprehension counterpart to a
    repo's *config* (``pr.self_approve`` / ``pr.merge_actor``), which only says
    what the repo's flow is designed for, not who is actually running it.

    Reuses :meth:`PRProvider.get_repo_policy` (github/gitea already read the
    caller's own permissions in that same settings call) rather than a second
    provider-specific primitive. Fail-open by construction: any exception, an
    unsupported provider, or a failed read all collapse to ``""`` (unknown) --
    never raises, never fabricates a denial. Feed the result to
    :func:`agent_worktrees.pr_contract.actor_merge_authority` to turn it into a
    merge-eligibility verdict.
    """
    try:
        policy = provider.get_repo_policy(repo, api_base=api_base, token=token)
    except Exception:
        return ""
    if not getattr(policy, "supported", False):
        return ""
    permission: str = getattr(policy, "viewer_permission", "") or ""
    return permission


def resolve_token(prcfg: object) -> str | None:
    """Resolve a provider token from config.

    Order: ``token_command`` (shell, stdout = token) > ``token_env`` (env-var
    name). An unsuccessful command raises if the environment cannot supply a
    fallback. Without a command or environment value, return None so providers
    such as ``gh`` can use ambient authentication.
    """
    from .token_command import cached_preflight_token, resolve_helper_command

    cmd = (getattr(prcfg, "token_command", "") or "").strip()
    env = (getattr(prcfg, "token_env", "") or "").strip()
    if cmd:
        if cached := cached_preflight_token(cmd, env):
            return cached
        resolved_cmd, helper_env = resolve_helper_command(cmd)
        exit_code: int | None = None
        stderr: str | bytes | None
        stdout: str | bytes | None
        try:
            run_kwargs: dict[str, Any] = {
                "shell": True, "capture_output": True, "text": True, "timeout": 30,
                **no_window_kwargs(),
            }
            if helper_env != os.environ:
                run_kwargs["env"] = helper_env
            r: subprocess.CompletedProcess[str] = subprocess.run(resolved_cmd, **run_kwargs)
        except subprocess.TimeoutExpired as exc:
            reason, stderr, stdout = "timed out", exc.stderr, exc.stdout
        except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
            reason, stderr, stdout = f"could not run ({type(exc).__name__})", None, None
        else:
            exit_code = r.returncode
            if exit_code == 0 and (token := r.stdout.strip()):
                return token
            reason = f"exited with code {exit_code}" if exit_code else "exited with code 0 but returned no token"
            stderr, stdout = r.stderr, r.stdout
        if fallback := os.environ.get(env):
            return fallback
        tail = stderr_tail(stderr, cmd, resolved_cmd, stdout)
        raise ProviderError(
            f"Token command {reason}" + (f": {tail}" if tail else "."),
            transient=True, error_kind="token_command_failed",
            details={"exit_code": exit_code, "stderr": tail},
        )
    return os.environ.get(env) or None


def account_token_for_slug(slug: str | None, prcfg: object) -> str | None:
    """Resolve the provider token for a repo, honoring its repo-scoped account.

    The gh-ops half of the repo-scoped identity layer.  Order:

    1. an explicitly configured ``pr.token_command`` / ``pr.token_env`` (the
       vault/env binding) always wins -- unchanged from :func:`resolve_token`;
    2. else, for the **github** provider only, when the repo's resolved account
       differs from the **active** ``gh`` account, mint that account's token
       (``gh auth token --user <account>`` via ``git_ops.gh_token_for_account``)
       so a cross-account PR authenticates as the owning identity;
    3. else None -- the provider uses its ambient CLI auth exactly as before.

    **Owner == active account: no override.** When the repo's account *is* the
    active ``gh`` account, do NOT mint and inject a ``--user`` token: ``gh``
    already authenticates as that user via its active credential (``gh auth
    token`` / GCM), and the separately-addressed ``--user`` token can be a
    stale/rotated value that returns 401 while the active token is valid. So we
    fall through to None and let the provider use gh's dynamic ambient auth.
    This mirrors the git auth-args path, which skips injection for the same
    reason (git_ops, #900) -- keeping PR auth dynamic rather than pinned to a
    possibly-stale minted token.

    v1 is GitHub-only: non-github providers (and github repos with no
    resolvable account) fall straight through to today's behavior, so this is
    additive and safe. A missing credential for an explicit repository account
    or account map raises ``ProviderError`` before provider execution; only an
    unconfigured derived-owner hint may fall back after a failed lookup.
    """
    tok = resolve_token(prcfg)
    if tok:
        return tok
    if (getattr(prcfg, "provider", "") or "") != "github":
        return None
    from .. import git_ops
    from ..github_credentials import account_selection
    from ..repos_registry_reader import RepositoryResolutionError

    try:
        selection = account_selection(slug)
    except RepositoryResolutionError as exc:
        raise ProviderError(str(exc)) from exc
    account = selection.login
    if not account:
        return None
    # Owner == active gh account -> use ambient auth, not a stale minted token.
    active = git_ops.active_gh_account()
    if active and active.casefold() == account.casefold():
        return None
    try:
        return git_ops.gh_token_for_target(selection)
    except git_ops.AccountCredentialError as exc:
        raise ProviderError(str(exc)) from exc


def run_cli(
    args: list[str],
    *,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
    timeout: float = 120,
    preserve_line_endings: bool = False,
    max_stdout_bytes: int | None = None,
    max_stderr_bytes: int = 8192,
) -> subprocess.CompletedProcess[str]:
    """Run a provider CLI, returning the completed process (never raises).

    Centralized so providers share one subprocess shape and tests can patch a
    single seam.  The caller inspects ``returncode``/``stdout``/``stderr``.
    Explicit diff reads may select strict UTF-8 capture without newline
    normalization; invalid UTF-8 then becomes a sanitized failure result.

    Three guards keep the "never raises" contract:

    - **PATHEXT resolution.** ``args[0]`` is resolved via ``shutil.which`` so a
      batch shim (``az`` -> ``az.cmd``, ``gh`` -> ``gh.cmd``) is found. Bare
      ``CreateProcess`` only appends ``.exe``, so an unresolved ``az`` would
      otherwise raise ``FileNotFoundError`` (WinError 2).
    - **Spawn failures become results, not exceptions.** A missing executable /
      spawn error is surfaced as ``returncode=127`` so it never aborts an
      unrelated command (e.g. ``create-pr``'s git work that already succeeded);
      the caller turns the non-zero result into a ``ProviderError`` it handles.
    - **Timeouts become sanitized results.** ``TimeoutExpired`` retains and
      formats its complete argv, which may include provider authentication
      headers. Convert it to ``returncode=124`` at this boundary and never retain
      secret-bearing command metadata in the returned result.
    """
    from .. import git_acquisition_budget

    full_env = {**os.environ, **(env or {})}
    exe = shutil.which(args[0], path=full_env.get("PATH")) or args[0]
    resolved = [exe, *args[1:]]
    sanitized = _sanitize_cli_args(resolved)
    try:
        budgeted = git_acquisition_budget.remaining_timeout(timeout)
    except TimeoutError as exc:
        return subprocess.CompletedProcess(
            args=sanitized, returncode=124, stdout="", stderr=str(exc),
        )
    if budgeted is not None:
        timeout = budgeted
    if max_stdout_bytes is not None:
        from .bounded_read_cli import run_bounded
        return cast(_RunBounded, run_bounded)(
            resolved, sanitized, env=full_env, input_text=input_text, timeout=timeout,
            max_stdout_bytes=max_stdout_bytes, max_stderr_bytes=max_stderr_bytes,
        )
    try:
        capture: _BinaryCapture | _TextCapture
        if preserve_line_endings:
            binary_capture: _BinaryCapture = {
                "input": input_text.encode("utf-8") if input_text is not None else None,
            }
            capture = binary_capture
        else:
            text_capture: _TextCapture = {
                "text": True, "encoding": "utf-8", "errors": "replace", "input": input_text,
            }
            capture = text_capture
        result = subprocess.run(
            resolved,
            capture_output=True,
            **capture,
            env=full_env,
            timeout=timeout,
            check=False,
        )
        return subprocess.CompletedProcess(
            args=sanitized,
            returncode=result.returncode,
            stdout=(
                cast(bytes, result.stdout).decode("utf-8") if preserve_line_endings
                else result.stdout
            ),
            stderr=(
                cast(bytes, result.stderr).decode("utf-8", errors="replace")
                if preserve_line_endings else result.stderr
            ),
        )
    except UnicodeError:
        return subprocess.CompletedProcess(
            args=sanitized, returncode=1, stdout="",
            stderr="provider command returned invalid UTF-8 data",
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            args=sanitized,
            returncode=124,
            stdout="",
            stderr=f"provider command timed out after {timeout}s",
        )
    except (FileNotFoundError, OSError) as exc:
        return subprocess.CompletedProcess(
            args=sanitized, returncode=127, stdout="", stderr=str(exc),
        )


def _sanitize_cli_args(args: list[str]) -> list[str]:
    """Return argv safe for result metadata, logs, and exception formatting."""
    sanitized: list[str] = []
    redact_next = False
    secret_flags = {"--api-key", "--password", "--token"}
    for arg in args:
        if redact_next:
            sanitized.append("[REDACTED]")
            redact_next = False
            continue

        lower = arg.casefold()
        if lower in secret_flags:
            sanitized.append(arg)
            redact_next = True
        elif lower.startswith("authorization:"):
            sanitized.append("Authorization: [REDACTED]")
        elif lower.startswith("authorization="):
            sanitized.append("authorization=[REDACTED]")
        elif lower.startswith("http.extraheader="):
            sanitized.append("http.extraheader=[REDACTED]")
        elif any(lower.startswith(f"{flag}=") for flag in secret_flags):
            sanitized.append(f"{arg.split('=', 1)[0]}=[REDACTED]")
        else:
            sanitized.append(arg)
    return sanitized


# Registry -- name -> provider class.  Imported lazily so a missing provider
# module never breaks unrelated commands.
_PROVIDERS = {
    "gitea": ("agent_worktrees.providers.gitea", "GiteaProvider"),
    "github": ("agent_worktrees.providers.github", "GitHubProvider"),
    "azure-devops": ("agent_worktrees.providers.azure_devops", "AzureDevOpsProvider"),
    "mock": ("agent_worktrees.providers.mock", "MockPRProvider"),
}


def get_provider(name: str) -> PRProvider:
    """Return a provider instance for ``name`` (raises ProviderError if unknown)."""
    import importlib

    entry = _PROVIDERS.get(name)
    if entry is None:
        known = ", ".join(sorted(_PROVIDERS))
        raise ProviderError(
            f"Unknown PR provider '{name}'. Known providers: {known}."
        )
    module_name, cls_name = entry
    try:
        module = importlib.import_module(module_name)
    except ImportError as e:  # pragma: no cover - defensive
        raise ProviderError(f"Provider '{name}' is not available: {e}") from e
    provider_type = cast(Callable[[], PRProvider], getattr(module, cls_name))
    return provider_type()


def scope_from_create_result(
    result: dict[str, Any],
    *,
    title: str,
    body: str,
    prcfg: object,
    machine: str = "",
) -> PRScope:
    """Build a :class:`PRScope` from create_pr's result dict + config.

    ``labels`` are templated with ``{machine}`` so a config entry like
    ``source:{machine}`` becomes ``source:anomalous-potato``.

    ``head`` prefers ``result["pr_head"]`` (an explicit ``<owner>:<branch>``
    head -- the role-aware fork-PR flow's publish step sets this when the
    branch was pushed to the caller's fork rather than the repo itself) over
    the plain ``result["branch"]``. Absent/empty ``pr_head`` falls back to
    ``branch`` unchanged -- today's behavior for every non-fork repo.
    """
    labels = tuple(
        lbl.replace("{machine}", machine) for lbl in (getattr(prcfg, "labels", ()) or ())
    )
    return PRScope(
        repo=str(result.get("repo", "")),
        head=str(result.get("pr_head") or result.get("branch", "")),
        base=str(result.get("default_branch", "")),
        title=title,
        body=body,
        api_base=getattr(prcfg, "api_base", "") or "",
        labels=labels,
    )


__all__ = [
    "PRProvider",
    "PRScope",
    "ProviderError",
    "PullResult",
    "account_token_for_slug",
    "get_provider",
    "resolve_token",
    "run_cli",
    "scope_from_create_result",
]
