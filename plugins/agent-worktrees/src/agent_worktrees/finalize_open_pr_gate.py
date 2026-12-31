"""finalize's backup open-PR gate -- defense-in-depth against a worktree
finalizing while its own attributed PR is still open.

Extracted out of ``finalize.py`` (at its grandfathered module-size ceiling)
rather than inlined there -- mirrors the ``pr_reconcile.py`` /
``session_host_liveness.py`` / ``worktree_probe.py`` precedent of landing new
capability in a fresh same-package module instead of chasing a shrinking
ceiling line-by-line.

``_pr_finalize_precondition`` (in ``finalize.py``) treats "content already
reachable on origin/<default>" as sufficient to finalize, reasoning that
content parity implies the tracked PR merged -- but content can
coincidentally match upstream for a different reason entirely (a *later* PR
happened to land patch-equivalent work; a squash collision) while THIS
worktree's own attributed PR is still sitting open on the provider.
:func:`assert_no_live_pr` is independent of that fast path: it live-reconciles
every tracked PR (not just the "active" one -- parallel PRs get their own
live re-check too, via :func:`reconcile_every_live_pr`) against the provider,
then refuses finalize while any of them is still genuinely open. A worktree
whose local record was never populated at all (``create-pr``/``set-pr`` were
bypassed) is outside this gate's reach -- it is a backup on top of the pr-*
tools establishing claims correctly, not a replacement for them.

:func:`content_exceeds_merged_head` is a second, orthogonal gate added here
for the same module-size reason (#4388): it catches a keep-alive worktree
that kept committing *after* its tracked PR merged -- a case
:func:`assert_no_live_pr` cannot see, since the merged PR is terminal, not
live.
"""

from __future__ import annotations

import contextlib
import contextvars
import re
from collections.abc import Callable, Iterator
from typing import Any, Literal
from urllib.parse import unquote, urlparse, urlsplit

from . import output, tracking
from .config import Config


def _authority_origin(value: str) -> tuple[str, str, int | None] | None:
    """Parse ``value`` (an ``authority_endpoint()`` result OR a tracked PR
    URL) into a comparable ``(scheme, host, port)`` origin triple, or
    ``None`` when it cannot be confidently parsed (no host). Port defaults
    per-scheme (``http`` -> 80, ``https`` -> 443) when not explicit, so
    ``http://host`` and ``http://host:80`` compare equal while
    ``http://host`` and ``https://host`` -- a DIFFERENT origin entirely --
    do not.
    """
    value = (value or "").strip()
    if not value:
        return None
    parsed = urlparse(value if "://" in value else f"//{value}")
    host = (parsed.hostname or "").lower()
    if not host:
        return None
    scheme = (parsed.scheme or "https").lower()
    port = parsed.port
    if port is None:
        port = {"http": 80, "https": 443}.get(scheme)
    return scheme, host, port


def _authority_path_parts(value: str) -> list[str]:
    """Extract the non-empty path segments of an ``authority_endpoint()``
    result or a tracked PR URL (e.g. Azure DevOps' organization segment in
    ``https://dev.azure.com/<org>``, or a path-hosted Gitea instance's root
    in ``https://forge.example/gitea``). GitHub's endpoint never carries a
    path, so this is empty for it.
    """
    value = (value or "").strip()
    if not value:
        return []
    parsed = urlparse(value if "://" in value else f"//{value}")
    return [part for part in (parsed.path or "").split("/") if part]


def _authority_matches(tracked_url: str, expected_endpoint: str) -> bool:
    """True iff ``tracked_url``'s authority is consistent with the
    configured provider's ``expected_endpoint`` -- the full origin (scheme,
    host, and effective port) must match exactly, AND when the expected
    endpoint itself carries a path (Azure DevOps' organization, or a
    path-hosted Gitea instance's root), the tracked URL's path must fall
    under that same root.

    Fails CLOSED (returns ``False``) whenever either side cannot be
    confidently parsed into a definite origin -- the caller must then
    treat the PR as indeterminate rather than silently skip the check.
    Comparing host[:port] alone is not enough either: it collapses
    ``http://`` and ``https://`` onto the same value, which would let a
    tracked PR on one scheme be confirmed against a configured endpoint on
    the OTHER scheme as though they were the same service. And two
    different Azure DevOps organizations -- or two different Gitea
    instances path-hosted on the same shared host -- would otherwise
    compare as the same authority, letting a stale tracked PR be re-queried
    against an unrelated org/instance and confirm the wrong merge.
    """
    tracked_origin = _authority_origin(tracked_url)
    expected_origin = _authority_origin(expected_endpoint)
    if tracked_origin is None or expected_origin is None:
        return False
    if tracked_origin != expected_origin:
        return False
    base_parts = _authority_path_parts(expected_endpoint)
    if not base_parts:
        return True
    tracked_parts = _authority_path_parts(tracked_url)
    return tracked_parts[: len(base_parts)] == base_parts


def dirty_worktree_error(worktree_path: str, *, wt_exists: bool) -> str | None:
    """Refuse a PR-mode finalize on uncommitted/untracked changes (#4400).

    ``_pr_finalize_precondition`` only inspects commits, never the working
    tree -- a modified or untracked file at an otherwise-safe merged head
    would silently be discarded by the destructive cleanup that follows it.
    Returns an error message when dirty, else ``None``.
    """
    if not wt_exists:
        return None
    from . import git_ops
    if git_ops.is_clean(cwd=worktree_path):
        return None
    detail = "\n".join(f"    {ln}" for ln in git_ops.get_dirty_files(cwd=worktree_path))
    return (
        f"Working tree has uncommitted changes. Commit or stash them before "
        f"finalizing:\n{detail}"
    )


def _current_commit_ref(cwd: str) -> str | None:
    """Resolve an existing HEAD and its checkout ref in one read."""
    from . import git_ops

    result = git_ops.git(
        "rev-parse", "HEAD", "--abbrev-ref", "HEAD", cwd=cwd, check=False,
    )
    lines = result.stdout.removesuffix("\n").split("\n")
    if (
        result.returncode != 0
        or len(lines) != 2
        or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", lines[0]) is None
    ):
        return None
    ref = lines[1]
    if ref and not ref.startswith("-") and not any(ord(c) <= 32 or ord(c) == 127 for c in ref):
        return ref
    return None


def resolve_precondition_ref(
    feature: str,
    worktree_id: str,
    worktree_path: str,
    *,
    cwd: str,
) -> str | None:
    """Resolve the ref that must represent this worktree's ACTUAL current
    content for ``_pr_finalize_precondition``'s safety checks (#4400).

    ``finalize._resolve_content_ref`` prefers a local ``feature/<slug>``
    snapshot branch when one exists -- correct for publishing
    (push-changes), but dangerous here: under the ``snapshot`` head scheme
    that branch is a FROZEN snapshot of the PR head at push time, distinct
    from the live checkout (#1804 keeps HEAD on ``worktree/<id>`` under
    refspec; a legacy flow can instead leave HEAD on the feature branch
    itself, `pr_ops.py`). A later commit on whichever branch is actually
    checked out would be invisible to a check that trusts the frozen
    snapshot instead -- letting both the upstream-content fast path and the
    merged-head check wrongly certify it safe.

    When the worktree directory is a live checkout, this trusts the current
    checkout (a named branch, or detached ``HEAD``) ONLY when neither
    tracked branch name this worktree can legitimately be on (``worktree/
    <id>``, or the tracked ``feature`` branch under the legacy flow) carries
    commits beyond it. Trusting *any* current checkout unconditionally --
    an unrelated branch, or a detached HEAD sitting behind the tracked
    branch -- would itself be a hole (#4400 rounds 7-8):
    ``validate_and_finalize`` deletes ``record.branch`` on cleanup
    regardless of what's checked out, so real, still-unmerged content
    sitting on a tracked branch the checkout has drifted away from must
    never go unvalidated. When the checkout can't be trusted (or the
    worktree directory is gone), this resolves ``worktree/<id>`` BEFORE
    ``feature`` (#4400 round 10) -- never delegating to
    ``_resolve_content_ref``, whose feature-preferring order is correct for
    publishing but would silently reintroduce the frozen-snapshot hole this
    function exists to close.
    """
    from pathlib import Path

    from . import git_ops
    worktree_ref = f"worktree/{worktree_id}"
    if Path(worktree_path).exists() and cwd == worktree_path:
        current = _current_commit_ref(cwd)
        if current and not _tracked_branch_ahead(
            feature, worktree_id, current, cwd=cwd,
        ):
            return current
    for ref in (worktree_ref, feature, "HEAD"):
        if ref and git_ops.ref_exists(ref, cwd=cwd):
            return ref
    return None


def _tracked_branch_ahead(
    feature: str, worktree_id: str, current: str, *, cwd: str,
) -> bool:
    """True iff either tracked branch name carries commits beyond ``current``
    (never counting what was already published when that branch was created)."""
    from . import git_ops
    from .finalize_ref import creation_point
    for tracked in (feature, f"worktree/{worktree_id}"):
        if not tracked or tracked == current or not git_ops.ref_exists(tracked, cwd=cwd):
            continue
        ahead = git_ops.git(
            "rev-list", "--count", tracked, f"^{current}", cwd=cwd, check=False,
        )
        count = ahead.stdout.strip()
        if ahead.returncode != 0 or not count.isascii() or not count.isdigit():
            return True
        if int(count) == 0:
            continue
        created = creation_point(tracked, cwd)
        if not created:
            return True
        ahead = git_ops.git(
            "rev-list", "--count", tracked, f"^{current}", f"^{created}", cwd=cwd, check=False,
        )
        if ahead.returncode != 0 or ahead.stdout.strip() != "0":
            return True
    return False


def pr_merge_status(record: tracking.WorktreeRecord, repo: Any) -> bool | None:
    """Tri-state merge lookup for ``record.pr`` (the ACTIVE tracked PR) --
    see :func:`_pr_entry_merge_status` for the full contract. ``False`` when
    there is no ``pr`` at all (nothing that could have merged); otherwise
    delegates to the entry-level lookup, which also repairs ``pr.head_sha``
    in place on a confirmed merge.

    Also best-effort repairs every OTHER tracked PR's own missing
    ``head_sha`` (:func:`repair_other_tracked_pr_heads`) -- this is the ONE
    call site every finalize path reaches unconditionally (the merged step of
    ``finalize_landing.pr_content_landed`` always calls it before the per-branch boundary check
    runs), so piggybacking the repair here, rather than requiring every
    caller to remember it separately, closes the gap for all of them.
    """
    pr = getattr(record, "pr", None)
    if not pr:
        return False
    try:
        repair_other_tracked_pr_heads(record, repo)
    except Exception:
        pass
    return _pr_entry_merge_status(pr, repo)


def _ado_organization(url: str, *, root: bool = False) -> str | None:
    """The Azure DevOps organization *url* names (``dev.azure.com/<org>`` or
    ``<org>.visualstudio.com``, https on the default port), casefolded; ``None``
    when it names none -- a host-only ``https://dev.azure.com`` included.

    With *root* (a configured endpoint, which provider reads use whole), *url*
    must be exactly the organization root: ``https://dev.azure.com/<org>`` or
    ``https://<org>.visualstudio.com`` (optionally ``/DefaultCollection``), with
    no other path, dot segment, query, fragment or credentials."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    host = (parts.hostname or "").casefold()
    if parts.scheme.casefold() != "https" or port not in (None, 443):
        return None
    segments = parts.path.split("/")[1:]
    if segments and segments[-1] == "":
        segments.pop()  # one optional trailing slash
    if host == "dev.azure.com":
        org = segments[0] if root and segments else next((seg for seg in segments if seg), "")
        extra = segments[1:]
    elif host.endswith(".visualstudio.com"):
        org = host.removesuffix(".visualstudio.com")
        extra = [] if [s.casefold() for s in segments] == ["defaultcollection"] else segments
    else:
        return None
    if root and (extra or parts.query or parts.fragment or parts.username is not None
                 or parts.password is not None):
        return None
    org = unquote(org).casefold()
    return org if org and org not in (".", "..") and "/" not in org else None


def _ado_authority_matches(tracked_url: str, endpoint: str) -> bool:
    """Same organization on either ADO host form; both sides must name one, and
    the configured endpoint must be exactly an organization root."""
    tracked, configured = _ado_organization(tracked_url), _ado_organization(endpoint, root=True)
    return tracked is not None and tracked == configured


def trusted_target(pr: Any, prcfg: Any, fallback: str = "") -> tuple[Any, str] | Literal[False] | None:
    """``(provider, slug)`` to read tracked *pr* from, only when the record can be
    trusted to name exactly this PR at the configured authority; ``False`` when no
    PR was ever opened (neither a number nor a repository); ``None`` otherwise
    (unresolvable, a different provider than the one configured, a PR URL on
    another authority, or no provider). Every provider read of a tracked PR --
    the merge lookup and both reconciles -- goes through this one check, so a
    stale record can never confirm an unrelated PR."""
    from .pr_reconcile import tracked_pr_slug
    number = getattr(pr, "number", None)
    slug = tracked_pr_slug(
        pr, fallback, getattr(prcfg, "api_base", "") or "", getattr(prcfg, "provider", "") or "",
    )
    if slug is None:
        return None
    if not number and not slug:
        return False
    if not number or not slug:
        return None
    provider_name = getattr(pr, "provider", "") or prcfg.provider
    if provider_name != prcfg.provider:
        # A legacy/stale record can retain a different provider than the
        # repo is now configured for; querying the configured provider with
        # that slug/number could confirm an unrelated merged PR and hand
        # back the wrong head. Fail closed rather than trust it (mirrors
        # pr_ops.py's active-PR mismatch check).
        return None
    try:
        from . import providers
        provider = providers.get_provider(prcfg.provider)
        tracked_url = (getattr(pr, "url", "") or "").strip()
        # Azure DevOps names one organization as ``dev.azure.com/<org>`` or
        # ``<org>.visualstudio.com``; a host-only endpoint names none. Only a
        # URL-derived slug, whose read is target-verified, may match across
        # those host forms; a stored ``project/repo`` keeps the strict origin
        # and path check.
        recorded = (getattr(pr, "repo", "") or fallback or "").strip()
        alias = prcfg.provider == "azure-devops" and "/" not in recorded
        matches = _ado_authority_matches if alias else _authority_matches
        if tracked_url and not matches(
                tracked_url, provider.authority_endpoint(getattr(prcfg, "api_base", "") or "")):
            # Same provider kind, but the configured authority has since
            # changed -- a different GitHub Enterprise host, a different Azure
            # DevOps organization on the shared dev.azure.com host, or a
            # different Gitea instance path-hosted on the same shared host.
            # Querying the NEW authority with the OLD slug/number can confirm
            # an unrelated merged PR there and hand back the wrong head.
            return None
    except Exception:
        return None
    from .pr_reconcile import require_verified_target
    return require_verified_target(provider, pr, fallback), slug


def pull_for(pr: Any, repo: Any) -> Any:
    """The configured provider's view of tracked *pr*: ``(provider, slug, number,
    token, PullResult)``; ``False`` when no PR was ever opened (neither ``number``
    nor ``repo``); ``None`` when it can't be trusted to name exactly this PR at the
    configured authority (:func:`trusted_target`), or the read failed. The one
    guarded read shared by the merge lookup and :func:`pr_base_ref`."""
    prcfg = getattr(repo, "pr", None)
    if prcfg is None:
        number, has_repo = getattr(pr, "number", None), bool(getattr(pr, "repo", ""))
        return False if not number and not has_repo else None
    from .pr_ado_read_binding import tracked_read_target
    target = tracked_read_target(pr, repo)
    if not target:
        return target
    provider, slug, prcfg = target
    number = int(pr.number)
    api_base = getattr(prcfg, "api_base", "") or ""
    reads = _READS.get()
    # A target-verified read must never reuse an unverified cached one.
    verified = bool(getattr(provider, "verifies_target", False))
    key = (prcfg.provider, api_base, slug.lower(), number, verified)
    if reads is not None and key in reads:
        return reads[key]
    try:
        from . import providers
        token = providers.account_token_for_slug(slug, prcfg)
        result = provider.get_pull(slug, number, api_base=api_base, token=token)
        pulled = provider, slug, number, token, result
    except Exception:
        pulled = None
    if reads is not None:
        reads[key] = pulled
    return pulled


#: Within one decision (:func:`one_read_per_pr`), each tracked PR is read from the
#: provider once: a merged head refresh and a base lookup share the same answer.
_READS: contextvars.ContextVar[dict[Any, Any] | None] = contextvars.ContextVar("pr_reads", default=None)


@contextlib.contextmanager
def one_read_per_pr() -> Iterator[None]:
    from .pr_ado_read_binding import remote_snapshots

    if _READS.get() is not None:
        yield
        return
    token = _READS.set({})
    try:
        with remote_snapshots():
            yield
    finally:
        _READS.reset(token)


def pr_base_ref(pr: Any, repo: Any) -> str:
    """The branch tracked *pr* targets, from the provider (``dev`` for a repo whose
    PRs land on ``dev`` while its default branch is ``main``); "" when unknown."""
    pulled = pull_for(pr, repo) if pr is not None else None
    return _result_base(pulled[4]) if pulled else ""


def _result_base(result: Any) -> str:
    return (getattr(result, "base_ref", "") or "").strip().removeprefix("refs/heads/")


def _result_merged(result: Any) -> bool:
    return bool(getattr(result, "merged", False)) or (
        (getattr(result, "state", "") or "").strip().lower() == "merged"
    )


def _pr_entry_merge_status(pr: Any, repo: Any) -> bool | None:
    """Tri-state merge lookup for a single tracked PR entry: ``True``
    (confirmed merged), ``False`` (confirmed NOT merged -- neither
    ``number`` nor ``repo`` recorded, meaning a PR was never even opened --
    nothing that could have merged), ``None`` (indeterminate: a PR record
    exists with identifying fields but is otherwise unqueryable -- exactly
    ONE of ``number``/``repo`` present, or a provider/network error, #4400
    rounds 13-14).

    Generalized out of :func:`pr_merge_status` (which calls this for
    ``record.pr``, the active PR) so :func:`repair_other_tracked_pr_heads`
    can apply the SAME authority-validated repair to every OTHER tracked PR
    entry too -- a worktree can carry more than one tracked
    :class:`~agent_worktrees.tracking.PRRecord` (``record.prs``), and each
    one's own merged ``head_sha`` is needed independently by
    ``content_exceeds_merged_head_any``'s per-branch boundary check.

    ``finalize_landing.pr_content_landed`` treats only ``True`` as merged, collapsing ``None`` into "not merged" for ITS OWN
    fail-closed purpose (never certify unmerged-or-unknown work safe to
    prune). That collapse is the wrong direction for a caller instead
    proving "definitely NOT yet merged, safe to skip the merged-head check"
    (:func:`upstream_match_is_trustworthy`) -- an indeterminate lookup
    (unlike "no PR tracked at all") must never be read as a confirmed
    non-merge. A record with only ONE of ``number``/``repo`` set is a
    broken/partial write, not "never opened" -- treating it as confirmed
    unmerged would let a tree-only upstream match certify and prune a
    record whose merge boundary genuinely can't be checked.
    """
    from . import pr_creation_reconcile, pr_creation_state
    if pr_creation_state.cancelled(pr) or pr_creation_reconcile.retired(pr):
        return False
    head_sha = (getattr(pr, "head_sha", "") or "").strip()
    if getattr(pr, "state", "") == "merged" and head_sha:
        return True
    pulled = pull_for(pr, repo)
    if pulled is False:
        return None if getattr(pr, "state", "") == "merged" else False
    if pulled is None:
        return None
    provider, slug, number, token, result = pulled
    prcfg = repo.pr
    try:
        if not _result_merged(result):
            return False
        # The provider's merged head is authoritative over a recorded one: a push
        # made outside this tool (a fork, a raw `git push`) leaves the recorded
        # head at an earlier commit, which would then falsely read as "carries
        # further commits".
        observed_head = (getattr(result, "head_sha", "") or "").strip()
        if not observed_head:
            # Best-effort fallback for providers whose get_pull() doesn't
            # eagerly report head_sha -- not every provider supports this
            # (e.g. Azure DevOps deliberately keeps observe_head()
            # unsupported, since it has no server-clock timestamp to
            # satisfy that method's contract; its merged head comes from
            # get_pull() above instead), so swallow any failure here.
            try:
                observed = provider.observe_head(
                    slug, int(number),
                    api_base=getattr(prcfg, "api_base", "") or "",
                    token=token,
                )
                observed_head = (getattr(observed, "head_sha", "") or "").strip()
            except Exception:
                observed_head = ""
        if observed_head:
            if observed_head != (getattr(pr, "head_sha", "") or "").strip():
                # Observation evidence describes the head it was taken for: not this one.
                pr.head_observed_at = ""
                pr.head_observed_api_base = ""
            pr.head_sha = observed_head
        pr.state = "merged"
        return True
    except Exception:
        return None


def refresh_merged_head(pr: Any, repo: Any) -> bool:
    """Re-read a merged PR's head from the provider before trusting a block.

    A record can carry ``state: merged`` with a stale ``head_sha`` (written
    before the provider's head was taken as authoritative, or recorded at an
    earlier push): the fast path in :func:`_pr_entry_merge_status` then never
    asks the provider again, and finalize refuses forever with "carries
    further commits". Called only on that refusing path, so a normal finalize
    makes no extra request. Returns True iff the provider confirmed the merge
    and reported a different head (now on ``pr``, with the old head's observation
    evidence cleared); otherwise ``pr`` is left exactly as it was."""
    fields = ("head_sha", "state", "head_observed_at", "head_observed_api_base")
    before = {f: getattr(pr, f, "") or "" for f in fields}
    pr.head_sha, pr.state = "", ""
    try:
        status = _pr_entry_merge_status(pr, repo)
    except Exception:
        status = None
    fresh = (getattr(pr, "head_sha", "") or "").strip()
    if status is not True or not fresh or fresh == before["head_sha"].strip():
        for f, value in before.items():
            setattr(pr, f, value)
        return False
    return True


def merged_content_exceeds(
    record: tracking.WorktreeRecord, content_ref: str | None, upstream: str | tuple[str, ...],
    *, cwd: str, repo: Any, upstream_overrides: dict[str, str] | None = None,
    live_checkout: bool | None = None,
) -> bool:
    """Check the boundary, retrying with refreshed merged PR heads on refusal."""
    def exceeds() -> bool:
        return content_exceeds_merged_head_any(
            record, content_ref, upstream, cwd=cwd, repo=repo,
            upstream_overrides=upstream_overrides, live_checkout=live_checkout,
        )

    with one_read_per_pr():
        if not exceeds():
            return False
        entries = [record.pr] + [
            p for p in (getattr(record, "prs", None) or [])
            if p is not record.pr and getattr(p, "state", "") == "merged"
        ]
        refreshed = [refresh_merged_head(entry, repo) for entry in entries if entry is not None]
        if any(refreshed):
            return exceeds()
        return True


def repair_other_tracked_pr_heads(record: tracking.WorktreeRecord, repo: Any) -> None:
    """Best-effort, authority-validated repair of every OTHER tracked PR's
    missing ``head_sha`` -- not just ``record.pr`` (the active entry).

    ``upstream_match_is_trustworthy`` only ever repairs ``record.pr`` before
    delegating to :func:`content_exceeds_merged_head_any`, which also
    inspects every ``record.prs[*]`` branch finalize's cleanup will
    force-delete and fails CLOSED when any such branch's own tracked PR is
    missing ``head_sha`` (:func:`_cleanup_branch_refs`). A legacy worktree
    carrying more than one merged PR could therefore never finalize even
    when every one of them is confirmable and repairable via the provider --
    only the active entry ever got the repair attempt. Call this before the
    boundary check so each OTHER entry gets the same chance.

    Mutates each repairable entry's ``head_sha``/``state`` in place via
    :func:`_pr_entry_merge_status` (same authority validation, same
    provider/network error handling). Never raises; a per-entry failure
    just leaves that entry's local state untouched, to be caught by the
    existing fail-closed boundary check.
    """
    active = getattr(record, "pr", None)
    for entry in getattr(record, "prs", None) or []:
        if entry is active:
            continue
        if (getattr(entry, "head_sha", "") or "").strip():
            continue
        if not getattr(entry, "number", None) or not (getattr(entry, "repo", "") or ""):
            continue
        try:
            _pr_entry_merge_status(entry, repo)
        except Exception:
            pass


def upstream_match_is_trustworthy(
    record: tracking.WorktreeRecord, content_ref: str | None, upstream: str, *,
    cwd: str, repo: Any, upstream_overrides: dict[str, str] | None = None,
    live_checkout: bool | None = None,
) -> bool:
    """Verify a tree-level match did not hide unpublished commits (e.g. reverts)."""
    from . import pr_creation_reconcile, pr_creation_state
    pr = getattr(record, "pr", None)
    if pr is not None and pr_creation_reconcile.retired(pr):
        recovery_head = (pr.creation.get("recovery_head", "") or "").strip()
        if not recovery_head or content_ref is None:
            return False
        extra = _extra_commit_count(content_ref, recovery_head, upstream, cwd=cwd)
        if extra is None or extra > 0:
            return False
        return not other_pr_branches_unreachable_from_upstream(record, upstream, cwd=cwd)
    if pr is not None and pr_creation_state.cancelled(pr):
        return not other_pr_branches_unreachable_from_upstream(record, upstream, cwd=cwd)
    head_sha = (getattr(pr, "head_sha", "") or "").strip()
    if not head_sha:
        merge_status = pr_merge_status(record, repo)
        head_sha = (getattr(pr, "head_sha", "") or "").strip()
        if not head_sha and merge_status is not False:
            return False
        if not head_sha:
            return not other_pr_branches_unreachable_from_upstream(
                record, upstream, cwd=cwd,
            )
    return not content_exceeds_merged_head_any(
        record, content_ref, upstream, cwd=cwd, repo=repo,
        upstream_overrides=upstream_overrides, live_checkout=live_checkout,
    )


def other_pr_branches_unreachable_from_upstream(
    record: tracking.WorktreeRecord, upstream: str, *, cwd: str,
) -> bool:
    """True iff any OTHER tracked PR branch carries commits unreachable from ``upstream``."""
    from . import git_ops, pr_creation_reconcile
    if not git_ops.ref_exists(upstream, cwd=cwd):
        return True
    prs = getattr(record, "prs", None) or []
    exempt_branches = {
        branch
        for pr in prs
        if (branch := (getattr(pr, "branch", "") or "").strip())
        and git_ops.ref_exists(branch, cwd=cwd)
        and pr_creation_reconcile.retired_pushed_only_landed(pr, upstream, cwd)
    }
    for pr in prs:
        branch = (getattr(pr, "branch", "") or "").strip()
        if not branch or not git_ops.ref_exists(branch, cwd=cwd) or branch in exempt_branches:
            continue
        count = _extra_commit_count(branch, upstream, upstream, cwd=cwd)
        if count is None or count > 0:
            return True
    return False


def merged_pr_block_message(
    record: tracking.WorktreeRecord, content_ref: str | None, upstream: str | tuple[str, ...], *,
    cwd: str, repo: Any = None, upstream_overrides: dict[str, str] | None = None,
    live_checkout: bool | None = None,
) -> str:
    """Report the first blocking boundary using the same bases as validation."""
    bases = (upstream,) if isinstance(upstream, str) else upstream
    active_head_sha = (getattr(record.pr, "head_sha", "") or "").strip()
    if content_ref and active_head_sha and bases:
        ref, head_sha = content_ref, active_head_sha
        count = _extra_commit_count(ref, head_sha, upstream, cwd=cwd)
        if count == 0:
            with one_read_per_pr():
                block = next(_cleanup_boundary_blocks(
                    record, content_ref, bases, cwd=cwd, repo=repo,
                    upstream_overrides=upstream_overrides, live_checkout=live_checkout,
                ), None)
            if block is not None:
                ref, head_sha, bases, count = block
        if count:
            return (
                f"Worktree/{record.worktree_id}: PR merged but carries further commits: "
                f"ref '{ref}' has {count} commit(s) beyond its merged head "
                f"{head_sha} and {', '.join(bases)}."
            )
    return (
        f"Worktree/{record.worktree_id}: PR merged, but its merge boundary "
        f"can't be verified (unresolvable head_sha/upstream/checkout ref) -- "
        f"refusing rather than certifying unverified content safe."
    )


def _cleanup_branch_refs(record: tracking.WorktreeRecord) -> list[tuple[str, str]]:
    return [(ref, (getattr(pr, "head_sha", "") or "").strip())
            for ref, pr in _cleanup_branches(record).items()]


def _cleanup_branches(record: tracking.WorktreeRecord) -> dict[str, Any]:
    """Match each branch cleanup can delete to its own PR, not a shared head.

    A reused name follows active PR recency (``opened_at``, then list index).
    A later rejected reuse cannot replace a non-rejected boundary: its head
    might contain the very unlanded commits the check needs to detect.
    """
    def _confirmed_rejected(pr: Any) -> bool:
        state = (getattr(pr, "state", "") or "").strip()
        return state not in tracking._PR_NON_TERMINAL and state != "merged"

    tracked = (getattr(record, "branch", "") or "").strip() or f"worktree/{record.worktree_id}"
    entries: dict[str, Any] = {tracked: record.pr}
    rejected = {tracked: False}
    all_prs = list(getattr(record, "prs", None) or [])
    # Same recency ordering as tracking.WorktreeRecord.active_pr: oldest
    # opened_at (missing -> "") first, original list position as the
    # tie-breaker -- never raw append order, which concurrent-save
    # reconciliation does not guarantee is chronological.
    ordered_prs = sorted(
        enumerate(all_prs),
        key=lambda item: ((getattr(item[1], "opened_at", "") or ""), item[0]),
    )
    for _original_index, pr in ordered_prs:
        branch = (getattr(pr, "branch", "") or "").strip()
        if not branch:
            continue
        is_rejected = _confirmed_rejected(pr)
        if not is_rejected or rejected.get(branch, True):
            entries[branch] = pr
            rejected[branch] = is_rejected
    return entries


def _extra_commit_count(
    content_ref: str, head_sha: str, upstream: str | tuple[str, ...], *,
    cwd: str, allow_creation_point: bool = True,
) -> int | None:
    """Count of commits on ``content_ref`` beyond ``head_sha``/``upstream``,
    or ``None`` when the count itself couldn't be determined (unresolvable
    ``content_ref``, or a failed ``rev-list`` -- including an unresolvable
    ``upstream``). Callers must treat ``None`` as inconclusive, never zero.
    ``upstream`` may be several published bases: a commit on any of them is
    upstream (a branch pulled forward onto one base, another onto a second).
    The graph query verifies every revision itself; option/path delimiters
    prevent an invalid revision from becoming an option or a path filter.
    """
    from . import git_ops
    from .finalize_ref import creation_point
    bases = (upstream,) if isinstance(upstream, str) else upstream
    excluded = (f"^{head_sha}", *(f"^{u}" for u in bases))
    extra = git_ops.git(
        "rev-list", "--count", "--end-of-options", content_ref, *excluded, "--",
        cwd=cwd, check=False,
    )
    stripped = extra.stdout.strip()
    if extra.returncode != 0 or not stripped.isascii() or not stripped.isdigit():
        return None
    count = int(stripped)
    if count == 0 or not allow_creation_point:
        return count
    created = creation_point(content_ref, cwd, published_bases=bases)
    if not created:
        return count
    extra = git_ops.git(
        "rev-list", "--count", "--end-of-options", content_ref, *excluded, f"^{created}", "--",
        cwd=cwd, check=False,
    )
    if extra.returncode != 0:
        return None
    stripped = extra.stdout.strip()
    return int(stripped) if stripped.isascii() and stripped.isdigit() else None


def content_exceeds_merged_head(
    record: tracking.WorktreeRecord, content_ref: str | None, upstream: str | tuple[str, ...], *, cwd: str,
) -> bool:
    """True iff ``content_ref`` carries commits beyond the tracked PR's merged
    head that are NOT already reachable from ``upstream``.

    ``content_ref`` must be the caller's LIVE-checkout resolution
    (``finalize_open_pr_gate.resolve_precondition_ref``, #4400), never
    ``_resolve_content_ref``'s feature-branch-preferring result: under the
    ``snapshot`` head scheme that branch is a frozen snapshot of the PR head
    at push time, distinct from the live checkout (#1804 keeps HEAD on
    ``worktree/<id>`` under refspec; a legacy flow can leave HEAD on the
    feature branch itself). Comparing against a frozen snapshot would
    silently miss later commits on the real checkout and let finalize prune
    real, un-PR'd work.
    Excluding commits already reachable from ``upstream`` (not just
    ``head_sha``) avoids a false positive after a normal squash merge or
    ``pr-complete``/``sync`` realignment: ``content_ref`` can legitimately
    sit on a later, upstream-confirmed commit (the squash commit itself, or
    a forward rebase) that is not an ancestor of the pre-merge ``head_sha``
    but *is* safely on ``upstream`` -- that must never count as "exceeds."
    Fail-closed: a missing/unresolvable ``head_sha``, a ``None``/unresolvable
    ``content_ref``, or a failed ``rev-list`` all count as "exceeds" -- never
    certifies newer work safe on an inconclusive check.
    """
    head_sha = (getattr(record.pr, "head_sha", "") or "").strip()
    if not head_sha or content_ref is None:
        return True
    count = _extra_commit_count(content_ref, head_sha, upstream, cwd=cwd)
    return count is None or count > 0


def content_exceeds_merged_head_any(
    record: tracking.WorktreeRecord, content_ref: str | None, upstream: str | tuple[str, ...], *,
    cwd: str, repo: Any = None, upstream_overrides: dict[str, str] | None = None,
    live_checkout: bool | None = None,
) -> bool:
    """Check the live content and each branch cleanup can delete."""
    if content_ref is None:
        return True
    with one_read_per_pr():
        if repo is not None:
            repair_other_tracked_pr_heads(record, repo)
        if content_exceeds_merged_head(record, content_ref, upstream, cwd=cwd):
            return True
        bases = (upstream,) if isinstance(upstream, str) else upstream
        return next(_cleanup_boundary_blocks(
            record, content_ref, bases, cwd=cwd, repo=repo,
            upstream_overrides=upstream_overrides, live_checkout=live_checkout,
        ), None) is not None


def _is_live_checkout(
    record: tracking.WorktreeRecord, cwd: str, repo: Any, live_checkout: bool | None,
) -> bool:
    if live_checkout is not None:
        return live_checkout
    from pathlib import Path
    resolved = Path(cwd).resolve()
    wt_path = (getattr(record, "worktree_path", "") or "").strip()
    if wt_path and Path(wt_path).exists():
        return resolved == Path(wt_path).resolve()
    wt_root = (getattr(repo, "worktree_root", "") or "").strip() if repo is not None else ""
    fallback = Path(wt_root) / record.worktree_id if wt_root else None
    return bool(fallback and fallback.exists() and resolved == fallback.resolve())


def _cleanup_boundary_blocks(
    record: tracking.WorktreeRecord, content_ref: str, bases: tuple[str, ...], *,
    cwd: str, repo: Any, upstream_overrides: dict[str, str] | None,
    live_checkout: bool | None = None,
) -> Iterator[tuple[str, str, tuple[str, ...], int | None]]:
    from . import git_ops

    active = record.pr
    tracked = (getattr(record, "branch", "") or "").strip() or f"worktree/{record.worktree_id}"
    active_feature = (getattr(active, "branch", "") or "").strip()
    protected = {tracked, f"worktree/{record.worktree_id}", active_feature}
    branches = _cleanup_branches(record)
    is_live = _is_live_checkout(record, cwd, repo, live_checkout)
    checkout = git_ops.git(
        "symbolic-ref", "--quiet", "HEAD", cwd=cwd, check=False,
    ).stdout.strip() if is_live else ""
    if is_live and content_ref != "HEAD":
        covered = {r if r.startswith("refs/") else f"refs/heads/{r}" for r in (content_ref, *branches)}
        if (not checkout or checkout not in covered) and git_ops.ref_exists("HEAD", cwd=cwd):
            active_head = (getattr(active, "head_sha", "") or "").strip()
            head_count = _extra_commit_count("HEAD", active_head, bases, cwd=cwd) if active_head else None
            if head_count != 0:
                yield "HEAD", active_head, bases, head_count
    for ref, pr in branches.items():
        # A deleted local branch is not retained work. A present but
        # unresolvable comparison still blocks.
        if ref == content_ref or not git_ops.ref_exists(ref, cwd=cwd):
            continue
        head = (getattr(pr, "head_sha", "") or "").strip()
        count = _extra_commit_count(ref, head, bases, cwd=cwd) if head else None
        checked_bases = bases
        if count != 0 and head and repo is not None and pr is not active and ref not in protected:
            full_ref = ref if ref.startswith("refs/") else f"refs/heads/{ref}"
            if checkout != full_ref:
                head, checked_bases, count = _historical_boundary(
                    pr, repo, full_ref, head, bases, count, cwd=cwd, upstream_overrides=upstream_overrides,
                )
        if count != 0:
            yield ref, head, checked_bases, count


def _historical_boundary(
    pr: Any, repo: Any, ref: str, head: str, bases: tuple[str, ...], count: int | None, *,
    cwd: str, upstream_overrides: dict[str, str] | None,
) -> tuple[str, tuple[str, ...], int | None]:
    from . import git_ops, pr_creation_reconcile, pr_creation_state
    from .finalize_landing import remote_ref

    if pr_creation_state.cancelled(pr) or pr_creation_reconcile.retired(pr):
        return head, bases, None
    pulled = pull_for(pr, repo)
    if not pulled or not _result_merged(pulled[4]):
        return head, bases, None
    observed_head = (getattr(pulled[4], "head_sha", "") or "").strip()
    if observed_head and observed_head != head and refresh_merged_head(pr, repo):
        head = pr.head_sha
        count = _extra_commit_count(ref, head, bases, cwd=cwd)
        if count == 0:
            return head, bases, count
    base = _result_base(pulled[4])
    if not base:
        return head, bases, None
    target = remote_ref(repo, base)
    if upstream_overrides:
        # Ref-lock fallback can only trust a SHA fetched in this invocation.
        target = upstream_overrides.get(target, "")
        if not target:
            return head, bases, None
    elif git_ops.git("show-ref", "--verify", "--quiet", "--", target, cwd=cwd, check=False).returncode:
        return head, bases, None
    if target in bases and count is not None:
        return head, bases, count
    checked = (target,) if count is None else tuple(dict.fromkeys((*bases, target)))
    full_ref = ref if ref.startswith("refs/") else f"refs/heads/{ref}"
    return head, checked, _extra_commit_count(
        full_ref, head, checked, cwd=cwd, allow_creation_point=False,
    )


def reconcile_every_live_pr(
    record: tracking.WorktreeRecord, config: Config,
) -> None:
    """Use ordinary reconciliation for every tracked PR and lingering claim."""
    try:
        from . import pr_reconcile
        pr_reconcile.reconcile_pr_state(record, config)
    except Exception:
        pass


def assert_no_live_pr(
    record: tracking.WorktreeRecord | None,
    config: Config,
    worktree_id: str,
    *,
    force: bool = False,
) -> bool:
    """Backup gate: refuse finalize while a *tracked* PR is still genuinely open.

    Always re-reads the provider first (:func:`reconcile_every_live_pr`) --
    never trusts the possibly-stale local ``state`` field -- so a PR merged or
    closed *externally* since the local record last saw it heals before this
    gate evaluates :meth:`~agent_worktrees.tracking.WorktreeRecord.has_live_pr`.
    Fail-open on a reconcile error (the reconcile helpers themselves already
    degrade to the untouched local state on any provider exception): a
    transient network/provider outage must not block finalize for every
    worktree that ever had a PR.

    ``force`` (the finalize CLI's ``--force-open-pr``) is the sole override,
    mirroring the obligation gate's move away from a soft env-var bypass: an
    open PR is exactly as much a real, external claim on this worktree's work
    as an unsettled resource obligation, so only an explicit, per-invocation
    operator decision may finalize anyway -- never an ambient env var.
    """
    if record is None or not record.prs:
        return True
    reconcile_every_live_pr(record, config)
    if not record.has_live_pr():
        return True
    live = [p for p in record.prs if not tracking._pr_is_terminal(p)]
    if force:
        output.warn(
            f"Worktree {worktree_id} has {len(live)} still-open tracked PR(s); "
            f"finalizing anyway (--force-open-pr):"
        )
        for p in live:
            print(f"  · {p.url or (f'#{p.number}' if p.number else p.branch or '(unopened)')}")
        return True
    output.err(
        f"Worktree {worktree_id} has {len(live)} still-open or unverified tracked PR(s) -- "
        "finalize is refused. This worktree's own attributed PR record says the work has "
        "not landed, and no provider read confirmed it closed, independent of any local "
        "content match with upstream:"
    )
    for p in live:
        label = p.url or (f"#{p.number}" if p.number else p.branch or "(unopened)")
        print(f"  · {label}")
    output.err(
        "Check the PR on its provider. If open, wait for it to merge (then 'agent-worktrees sync' + finalize), "
        "merge it now ('agent-worktrees pr-merge <#> --now'), or -- only when "
        "it is genuinely superseded/abandoned and you have confirmed that on "
        "the provider -- pass 'finalize --force-open-pr' to override."
    )
    return False


def pr_precondition_recheck(
    record: tracking.WorktreeRecord,
    repo: Any,
    worktree_path: str,
    anchor: str,
    *,
    precondition_fn: Callable[..., Any],
) -> str | None:
    """Re-run the dirty-tree guard + full PR-mode precondition (#4400 round
    16). Returns an error message on failure, else ``None``. Shared by
    finalize's pre-reconciliation AND last-moment re-checks -- callers own
    the rollback + early return. ``precondition_fn`` is
    ``finalize._pr_finalize_precondition`` -- passed in rather than imported
    to avoid a hard cross-module cycle at import time.
    """
    from pathlib import Path
    dirty_err = dirty_worktree_error(worktree_path, wt_exists=Path(worktree_path).exists())
    if dirty_err:
        return dirty_err
    ok, err = precondition_fn(record, repo, worktree_path, anchor)
    return None if ok else (err or "PR finalize precondition not met.")
