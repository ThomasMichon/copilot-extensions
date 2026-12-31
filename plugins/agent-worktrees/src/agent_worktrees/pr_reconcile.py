"""Out-of-band PR-state reconcile for a single worktree record
(agent-worktrees-fleet-flows Phase 2, #2740).

Extracted out of ``pr_ops.py`` (which is at its grandfathered module-size
ceiling) rather than inlined there -- mirrors the ``session_host_liveness.py``
/ ``worktree_probe.py`` / ``list_views_cli.py`` precedent of landing new
capability in a fresh same-package module instead of chasing a shrinking
ceiling line-by-line.

``pr_status``/``pr_ready``/``create_pr`` already reconcile the active PR
against the provider (:func:`pr_ops._reconcile_active_pr`) -- but only when
one of those *render-time* paths actually runs, which requires a live session
driving the worktree. A ``finalized`` worktree (or any worktree nobody is
currently working in) never gets one of those calls, so its stale ``open`` PR
tag never heals on its own (#2102). Separately, a tracked PR record that is
missing its ``number`` (``create_pr`` pushed the branch and the provider
opened the PR, but the process was interrupted before the number was
persisted) is invisible to ``_reconcile_active_pr`` entirely, since it needs a
number to look the PR up (#2146).

:func:`reconcile_pr_state` is the single entry point the ``reconcile`` verb
(``reconcile_cli.py``) calls per tracked record, regardless of the worktree's
``status`` -- so a fleet-wide/out-of-band sweep can heal every stale or
number-less PR record without depending on anyone actively working in that
worktree.
"""

from __future__ import annotations

from typing import Any

from . import tracking
from .config import Config
from .pr_ops import _reconcile_active_pr


def tracked_pr_slug(
    pr: tracking.PRRecord, fallback: str = "", api_base: str = "", provider: str = "",
) -> str | None:
    """The hosting ``owner/name`` a tracked PR lives in: ``pr.repo``, else *fallback*
    (the worktree record's own ``repo``).

    Older records keep the project name (``my-project``), not the hosting owner/name
    the provider needs: asking for it fails, so a PR merged long ago reads as open
    forever and finalize refuses the worktree. The tracked PR URL names the real
    repository. The URL and the number are stored separately, so they must name
    the same PR, or a stale record could certify a different change: then this is
    ``None`` (unresolvable; never guess). ``""`` when nothing is recorded. The one
    resolution every provider read of a tracked PR shares."""
    import re
    from urllib.parse import unquote, urlsplit, urlunsplit

    from .pr_ops import _repo_slug_from_pr_url

    slug = (getattr(pr, "repo", "") or fallback or "").strip()
    if "/" in slug:
        return slug
    url = (getattr(pr, "url", "") or "").strip()
    if not url:
        return None if slug else ""
    # Only the path names the PR: a query (an ADO ``?_a=files`` tab link) or
    # fragment never supplies the number or the repository.
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    # One optional trailing slash; any other empty segment is refused below.
    path = parts.path[:-1] if parts.path.endswith("/") else parts.path
    # The effective provider picks the one URL grammar it accepts: an Azure
    # DevOps path never names a GitHub/Gitea PR, nor the reverse.
    kind = (getattr(pr, "provider", "") or provider or "").strip()
    marker = {"azure-devops": "pullrequest", "": "pulls?|pullrequest"}.get(kind, "pulls?")
    url_number = re.search(rf"/(?:{marker})/(\d+)$", path, re.IGNORECASE)
    number = getattr(pr, "number", None)
    if url_number is None:
        return None
    try:
        # An oversized digit run exceeds int()'s conversion limit: unresolvable.
        if number and int(url_number.group(1)) != int(number):
            return None
    except ValueError:
        return None
    # Azure DevOps addresses a repository as ``<project>/_git/<repo>`` under
    # either ``dev.azure.com/<org>`` or ``<org>.visualstudio.com`` (optionally
    # ``/DefaultCollection``); its provider reads ``project/repo``. Only that
    # whole route names a PR: no extra or missing segments. URL segments are
    # percent-encoded; the provider encodes again, so decode them here.
    if re.search(r"/pullrequest/\d+$", path, re.IGNORECASE):
        # A dot or empty segment could resolve outside the organization the
        # authority check compares the raw prefix against.
        if any(unquote(seg) in ("", ".", "..") for seg in path.split("/")[1:]):
            return None
        host = (parts.hostname or "").casefold()
        if host == "dev.azure.com":
            prefix = r"/[^/]+"
        elif host.endswith(".visualstudio.com"):
            prefix = r"(?:/DefaultCollection)?"
        else:
            return None
        ado = re.fullmatch(
            rf"{prefix}/([^/]+)/_git/([^/]+)/pullrequest/\d+", path, re.IGNORECASE,
        )
        if ado is None:
            return None
        project, name = unquote(ado.group(1)), unquote(ado.group(2))
        # An encoded slash would add a separator to the ``project/repo`` slug.
        if "/" in project or "/" in name:
            return None
        return f"{project}/{name}"
    if kind == "azure-devops":
        return None
    bare = urlunsplit((parts.scheme, parts.netloc, path, "", ""))
    return _repo_slug_from_pr_url(bare, api_base) or slug or None


class _VerifiedTargetProvider:
    """Accept a read of a URL-derived Azure DevOps slug only when the provider
    proved the response names that project and repository: ADO looks a PR up
    by organization and number alone."""

    verifies_target = True

    def __init__(self, provider: Any) -> None:
        self._provider = provider

    def __getattr__(self, name: str) -> Any:
        return getattr(self._provider, name)

    def get_pull(self, repo: str, number: int, **kwargs: Any) -> Any:
        pull = self._provider.get_pull(repo, number, **kwargs)
        project, _, name = repo.partition("/")
        # A URL addresses the project and repository by name or by ID, as
        # native observation's ``validate_target`` accepts.
        projects, repositories = (
            {str(getattr(pull, f"target_{field}{suffix}", "") or "").casefold() for suffix in ("", "_id")} - {""}
            for field in ("project", "repository")
        )
        if project.casefold() not in projects or name.casefold() not in repositories:
            raise RuntimeError("provider response does not name the tracked PR's repository")
        return pull

    # Native observation validates the target in its own response; the plain
    # ``az repos pr show`` snapshot does so on request, from the same response
    # it builds the snapshot from -- one provider read either way.
    def get_snapshot(self, repo: str, number: int, **kwargs: Any) -> Any:
        return self._provider.get_snapshot(repo, number, verify_target=True, **kwargs)

    def get_configured_snapshot(self, repo: str, number: int, **kwargs: Any) -> Any:
        return self._provider.get_configured_snapshot(repo, number, verify_target=True, **kwargs)


def require_verified_target(provider: Any, pr: tracking.PRRecord, fallback: str = "") -> Any:
    """*provider*, wrapped to require target proof when the slug came from the URL."""
    recorded = (getattr(pr, "repo", "") or fallback or "").strip()
    if "/" in recorded or getattr(provider, "name", "") != "azure-devops":
        return provider
    return _VerifiedTargetProvider(provider)


def live_provider(
    provider: Any, active: tracking.PRRecord, record: tracking.WorktreeRecord | None,
) -> Any:
    """*provider* for a live ``pr-status`` read of *active*, target-verified
    when its slug came from the tracked URL."""
    return require_verified_target(provider, active, (getattr(record, "repo", "") if record else "") or "")


UNTRUSTED_LIVE_TARGET = (
    "tracked PR URL does not name the configured provider authority and PR "
    "number; live evidence unavailable"
)


def live_target_repo(
    active: tracking.PRRecord, record: tracking.WorktreeRecord | None, prcfg: Any,
) -> str | None:
    """The repository slug a live read of *active* uses.

    A recorded ``owner/name`` is used as before. A slug recovered from the
    tracked URL must pass the reconcile's ``trusted_target`` check (same
    provider, authority and PR number); otherwise ``None``: live evidence is
    unavailable and the provider is not queried."""
    fallback = (getattr(record, "repo", "") if record else "") or ""
    recorded = (active.repo or fallback).strip()
    if "/" in recorded or not (active.url or "").strip():
        return recorded
    from .finalize_open_pr_gate import trusted_target

    target = trusted_target(active, prcfg, fallback)
    return target[1] if target else None


def heal_numberless_active_pr(
    record: tracking.WorktreeRecord | None, config: Config,
) -> bool:
    """Resolve a number-less active PR by its head branch (#2146).

    A tracked PR record can be missing its ``number`` when ``create_pr`` pushed
    the feature branch and the provider opened the PR, but the process was
    interrupted (context loss, network blip) before the returned number was
    persisted. Such a record is invisible to :func:`pr_ops._reconcile_active_pr`
    (which needs a number to look the PR up) and to ``pr-status``/the Picker --
    it looks like there is no PR at all.

    Resolves it via :meth:`PRProvider.find_pull_by_head` keyed on the record's
    tracked feature branch (``active.branch``), across every PR state (so a
    since-merged PR heals too, not just a still-open one). No-op (returns
    False) when there is no active PR, it already has a number, it has no
    tracked branch to search by, or the provider can't resolve it
    (unconfigured/unreachable/unsupported, or genuinely no matching PR).
    Persists synchronously on a match.
    """
    if record is None:
        return False
    active = record.active_pr()
    if active is None or active.number is not None or not active.branch:
        return False
    if active.state == "abandoned":
        return False
    from . import pr_creation_reconcile

    if pr_creation_reconcile.retired(active):
        return False
    prcfg = config.default_repo.pr
    provider_name = active.provider or prcfg.provider
    target_repo = active.repo or (record.repo or "")
    try:
        from . import providers

        provider = providers.get_provider(provider_name)
        token = providers.account_token_for_slug(target_repo, prcfg)
        found = provider.find_pull_by_head(
            target_repo, active.branch,
            api_base=getattr(prcfg, "api_base", "") or "", token=token,
        )
    except Exception:
        # Provider unconfigured/unreachable/unsupported -- leave the number-
        # less record as-is rather than guessing.
        return False
    if found is None or found.number is None:
        return False
    active.number = found.number
    active.url = found.url or active.url
    active.provider = active.provider or provider_name
    active.repo = target_repo
    if not active.opened_at:
        active.opened_at = tracking._now_iso()
    # Unlike _reconcile_active_pr (which only ever *advances* a known state to
    # terminal), a number-less record's prior state was a placeholder (e.g.
    # "creating") -- always adopt the provider's real state, terminal or not.
    active.state = "merged" if found.merged else (found.state or active.state)
    if tracking._pr_is_terminal(active) and not active.closed_at:
        active.closed_at = tracking._now_iso()
    tracking.save_record(record)
    return True


def reconcile_pr_state(
    record: tracking.WorktreeRecord | None, config: Config,
    *, best_effort: bool = False,
) -> bool:
    """Full out-of-band PR-state reconcile for one worktree record.

    Heals a number-less active PR first, then reconciles all tracked PRs and
    lingering terminal PR claims. Returns True for a changed PR number/state
    or claim disposition, including a claim-only repair of a cached closure.
    Best-effort Picker calls leave synchronous number-less healing to foreground
    reconciliation and never enter that helper's blocking save.
    """
    if record is None:
        return False
    before = ([(p.number, p.state) for p in record.prs],
              [(c.kind, c.ref, c.state) for c in record.resources])
    healed = False if best_effort else heal_numberless_active_pr(record, config)
    _reconcile_active_pr(record, config, best_effort=best_effort)
    after = ([(p.number, p.state) for p in record.prs],
             [(c.kind, c.ref, c.state) for c in record.resources])
    return healed or before != after
