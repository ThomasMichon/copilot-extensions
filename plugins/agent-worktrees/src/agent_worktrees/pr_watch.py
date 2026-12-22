"""``pr-watch`` -- block until a pull request moves, then wake the caller.

The provider-generic port of the multi-machine system ``tools/pr-watch`` script into the
plugin.  It owns the **network + timing** half of the watcher (poll, retry,
timeout, baseline); the **pure transition logic** lives in
:mod:`agent_worktrees.pr_contract` (``compute_events`` / ``Baseline``), and the
**provider read** (``get_snapshot``) lives in the provider plugins.  The review
backend -- host, token, and (later) verdict vocabulary -- is a multi-machine system
**binding** supplied by ``PRConfig``; nothing here hardcodes Gitea.

An agent that just opened a PR fires ``pr-watch wait`` as a background task; the
task polls the provider and blocks until a target transition (a review by
someone other than the author, a mergeability flip, or the PR merging/closing),
then prints the event JSON and exits 0.  The Copilot CLI surfaces the
background-task completion as a new turn, waking the otherwise-idle session so it
can address feedback, re-push, or finalize -- unattended.

Exit codes: 0 = transition or actionable consent update, 124 = timed out,
3 = provider/auth error, 2 = usage error.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any, cast

from . import pr_contract as pc
from .pr_checks import checks_payload
from .pr_consent import consent_argv, consent_command, consent_update_key
from .pr_occupancy import occupancy_from_readiness
from .pr_observation import configured_snapshot
from .providers import ProviderError, account_token_for_slug, get_provider
from .providers.observation_credentials import CredentialSource


@dataclass
class WaitResult:
    matched: bool
    payload: dict[str, Any] = field(default_factory=dict)
    poll_error: ProviderError | None = None


def decorate_events(
    events: list[dict[str, Any]], repo: str, pr: int, snap: pc.PRSnapshot,
    *,
    automerge_label: str = "",
    hold_labels: tuple[str, ...] = (),
    wip_title_prefixes: tuple[str, ...] = (),
    approval_required: bool = True,
    allow_stale_approval: bool = False,
    stale_approval_head_sha: str = "",
    stale_approval_head_observed_at: str = "",
    review_blocking: bool = True,
    dismiss_stale_reviews: bool | None = None,
    flow_profile: str = pc.PROFILE_PR_AGENT_MERGE,
) -> dict[str, Any]:
    """Wrap the raw transition list into the final result payload.

    The base keys are field-for-field identical to the multi-machine system
    ``tools/pr-watch`` payload so a thin shim delegating here is a drop-in (same
    keys, same JSON shape). Additively, a **``merge``** block
    (:func:`pr_contract.merge_readiness`) reports what stands between the PR and
    a merge -- crucially ``needs_consent`` / ``consent_action`` -- so a caller
    woken by an ``approved`` transition learns it must still *grant merge
    consent* (add the auto-merge label) rather than assuming the PR will merge on
    its own. The consent vocabulary is a multi-machine system binding passed in by the CLI
    (``automerge_label`` etc.); with none configured the block degrades to a
    verdict/merge-state readout with no action. ``review_blocking`` (default
    ``True``) forwards to :func:`pr_contract.merge_readiness` -- ``False``
    reports a bare comment as the ``"COMMENTED"`` verdict for a repo whose
    reviewer cannot render a binding one.

    A ``pr-self-merge`` repo's raw ``eligible``/``reason`` pair here reflects
    only the human-approval gate, which can read as a hard block even when
    the acting identity actually holds a live Maintainer-bypass right on that
    gate (ThomasMichon/copilot-extensions#3638). This function has no
    provider/token access to resolve that bypass note itself -- the caller
    (``pr_cli.py``'s ``wait`` dispatch) resolves it with a single live read
    *after* :func:`run_wait` returns (never before a potentially long/
    unbounded wait, which could report since-revoked authorization as
    current fact) and merges it into the returned payload directly.
    """
    payload = {
        "repo": repo,
        "pr": pr,
        "events": events,
        "transitions": [e["event"] for e in events],
        "pr_state": snap.pr_state,
        "merged": snap.merged,
        "mergeable": snap.mergeable,
        **checks_payload(
            snap.checks_state, snap.check_failures,
            complete=snap.checks_complete, omitted=snap.check_failures_omitted,
            superseded_failures=snap.superseded_check_failures,
            superseded_omitted=snap.superseded_check_failures_omitted,
        ),
        "head_sha": snap.head_sha,
        "base_ref": snap.base_ref,
        "cursor": pc.Baseline.from_snapshot(snap).to_cursor(),
    }
    payload["merge"] = occupancy_from_readiness(
        pc.merge_readiness(
            snap,
            automerge_label=automerge_label,
            hold_labels=hold_labels,
            wip_title_prefixes=wip_title_prefixes,
            approval_required=approval_required,
            allow_stale_approval=allow_stale_approval,
            stale_approval_head_sha=stale_approval_head_sha,
            stale_approval_head_observed_at=stale_approval_head_observed_at,
            review_blocking=review_blocking,
            dismiss_stale_reviews=dismiss_stale_reviews,
            operation=(
                "direct"
                if flow_profile == pc.PROFILE_PR_SELF_MERGE
                else "consent"
            ),
        )
    )
    if snap.observation is not None:
        payload["observation"] = snap.observation.to_dict()
    return payload


def run_wait(
    *,
    repo: str,
    pr: int,
    until: list[str],
    baseline: pc.Baseline | None,
    fetch: Callable[[], pc.PRSnapshot],
    timeout: float,
    interval: float,
    automerge_label: str = "",
    hold_labels: tuple[str, ...] = (),
    wip_title_prefixes: tuple[str, ...] = (),
    approval_required: bool = True,
    allow_stale_approval: bool = False,
    stale_approval_head_sha: str = "",
    stale_approval_head_observed_at: str = "",
    review_blocking: bool = True,
    dismiss_stale_reviews: bool | None = None,
    flow_profile: str = pc.PROFILE_PR_AGENT_MERGE,
    default_branch: str = "",
    now: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
    on_poll: Callable[[pc.PRSnapshot], None] | None = None,
    on_error: Callable[[ProviderError], None] | None = None,
) -> WaitResult:
    """Poll until a target transition, actionable consent update, or timeout.

    ``baseline`` of ``None`` means auto-baseline: the first successful poll
    establishes the reference ("notify me of changes from now on"), except that
    an already-**terminal** state (merged / closed-unmerged) at the first poll
    still fires -- otherwise arming a wait moments after a fast merge baselines
    ON the terminal state and hangs (test-chamber #1139).  Transient provider
    errors are tolerated (retried next interval); permanent ones propagate so a
    bad token / wrong repo fails fast instead of hanging the full timeout.
    Current-head approval needing author consent is a separate state update,
    regardless of ``until``; only a delivered update's cursor acknowledges it.

    The consent binding (``automerge_label`` / ``hold_labels`` /
    ``wip_title_prefixes`` / ``approval_required`` /
    ``allow_stale_approval`` / ``review_blocking``) is forwarded to
    :func:`decorate_events` so the fired payload's ``merge`` block reports
    whether the caller must still grant merge consent.

    This function has no provider/token access, so it never resolves a
    self-merge-bypass note itself -- see :func:`decorate_events`'s docstring
    for where/why that happens instead.
    """
    import time as _time

    now = now or _time.monotonic
    sleep = sleep or _time.sleep
    acknowledged = baseline.consent_update if baseline is not None else ""
    observation_cursor = baseline.observation_cursor if baseline is not None else ""

    def _decorate(events: list[dict[str, Any]], snap: pc.PRSnapshot) -> dict[str, Any]:
        nonlocal acknowledged, observation_cursor
        payload = decorate_events(
            events, repo, pr, snap,
            automerge_label=automerge_label,
            hold_labels=hold_labels,
            wip_title_prefixes=wip_title_prefixes,
            approval_required=approval_required,
            allow_stale_approval=allow_stale_approval,
            stale_approval_head_sha=stale_approval_head_sha,
            stale_approval_head_observed_at=stale_approval_head_observed_at,
            review_blocking=review_blocking,
            dismiss_stale_reviews=dismiss_stale_reviews,
            flow_profile=flow_profile,
        )
        key = consent_update_key(
            snap, payload["merge"], flow_profile=flow_profile,
            default_branch=default_branch,
        )
        if key:
            payload["merge"]["consent_command"] = consent_command(repo, pr)
            payload["merge"]["consent_argv"] = consent_argv(repo, pr)
            if key != acknowledged:
                payload["updates"] = ["consent_required"]
        else:
            acknowledged = ""
        returned = replace(
            pc.Baseline.from_snapshot(
                snap, dismiss_stale_reviews=dismiss_stale_reviews,
                previous_observation_cursor=observation_cursor,
            ), consent_update=key,
        )
        observation_cursor = returned.observation_cursor
        payload["cursor"] = returned.to_cursor()
        return payload

    deadline = now() + timeout if timeout > 0 else None
    base = baseline
    last_snap: pc.PRSnapshot | None = None
    while True:
        poll_error = None
        try:
            snap: pc.PRSnapshot | None = fetch()
        except ProviderError as exc:
            if not exc.transient:
                raise
            poll_error = exc
            if on_error is not None:
                on_error(exc)
            snap = None
        if snap is not None:
            last_snap = snap
            if on_poll is not None:
                on_poll(snap)
            payload = _decorate([], snap)
            if base is None:
                # Auto-baseline = "changes from here on" -- but diff the first
                # snapshot against a zero TERMINAL baseline so an already-merged
                # / already-closed PR fires immediately (pre-existing reviews and
                # not-yet-computed mergeability do NOT fire; only terminal does).
                first_base = replace(
                    pc.Baseline.from_snapshot(
                        snap, dismiss_stale_reviews=dismiss_stale_reviews,
                    ),
                    merged=False, closed=False,
                )
                events = pc.compute_events(
                    first_base, snap, until,
                    dismiss_stale_reviews=dismiss_stale_reviews,
                )
                if events:
                    return WaitResult(True, _decorate(events, snap))
                base = pc.Baseline.from_snapshot(
                    snap, dismiss_stale_reviews=dismiss_stale_reviews,
                )
            else:
                # Lazily complete a not-yet-known mergeable baseline: the provider
                # may compute the flag asynchronously (and a --since re-arm starts
                # it unknown), so adopt the first concrete value WITHOUT firing --
                # only a later flip is a real transition.
                if base.mergeable is None and snap.mergeable is not None:
                    base = replace(base, mergeable=snap.mergeable)
                # Same for the CI rollup + approval baseline (#225): a cursor-only
                # re-arm starts them unknown, so adopt the first concrete value
                # without firing -- only a later regression is a transition.
                if base.checks_state == "" and snap.checks_state:
                    base = replace(base, checks_state=snap.checks_state)
                # A re-run resets the terminal-outcome reference: once checks go
                # back to "pending" (a fresh run in flight), the NEXT terminal
                # result -- success or failure -- is a genuinely new outcome and
                # must fire even if it lands on the same state a stale baseline
                # already held (success -> pending -> success is a real
                # completion a self-merge-eligible wait cares about, not a
                # no-op; a static baseline that never tracked the intervening
                # "pending" would otherwise suppress it indefinitely).
                if snap.checks_state == "pending" and base.checks_state != "pending":
                    base = replace(base, checks_state="pending")
                if base.approved is None:
                    base = replace(base, approved=(
                        pc.effective_verdict(
                            snap.reviews, snap.head_sha, snap.author,
                            dismiss_stale_reviews=dismiss_stale_reviews,
                        ) == "APPROVED"
                    ))
                if not base.observation_cursor and snap.observation is not None:
                    base = replace(base, observation_cursor=pc.Baseline.from_snapshot(snap).observation_cursor)
                events = pc.compute_events(
                    base, snap, until,
                    dismiss_stale_reviews=dismiss_stale_reviews,
                )
                if events:
                    return WaitResult(True, _decorate(events, snap))
            if payload.get("updates"):
                return WaitResult(True, payload)

        if deadline is not None and now() >= deadline:
            # #3486: on timeout, still return the current-state snapshot -- the
            # same verdict/merge block a fired transition carries (with an empty
            # transition list) -- so a short-timeout pr-watch doubles as a
            # one-shot read instead of emitting a bare, unactionable timed_out.
            if last_snap is not None:
                payload = _decorate([], last_snap)
                payload["timed_out"] = True
                return WaitResult(False, payload, poll_error)
            return WaitResult(False, {"repo": repo, "pr": pr, "timed_out": True}, poll_error)
        if deadline is not None:
            sleep(max(0.0, min(interval, deadline - now())))
        else:
            sleep(interval)


def build_fetch(
    prcfg: Any,
    repo: str,
    number: int,
    *,
    api_base: str = "",
    token: str | None = None,
    credential_source: CredentialSource | None = None,
) -> Callable[[], pc.PRSnapshot]:
    """Build a ``() -> PRSnapshot`` fetcher from the repo's PR binding.

    Resolves the provider (``prcfg.provider``), the API base (explicit
    ``api_base`` override else ``prcfg.api_base``), and the token (explicit
    ``token`` override else ``resolve_token(prcfg)`` -- the vault/env binding).
    The provider's ``get_snapshot`` does the actual read; an unsupported provider
    raises :class:`ProviderError` here (fail fast), never a hang.
    Azure DevOps refreshes its binding on each poll. Other token commands are
    resolved on demand and cached after success.
    A selected ``credential_source`` bypasses legacy token resolution and renews
    at each native request, not at this fetcher's construction or polling cycle.
    """
    provider = get_provider(getattr(prcfg, "provider", "gitea") or "gitea")
    base = (api_base or getattr(prcfg, "api_base", "") or "").strip()
    if credential_source is not None:
        if token is not None or provider.name not in ("github", "gitea", "azure-devops"):
            raise ProviderError("Renewable observation credentials require a supported read-only binding")
        return lambda: configured_snapshot(
            provider, repo, number, prcfg=prcfg, api_base=base, credential_source=credential_source,
        )
    refresh_binding = token is None and getattr(prcfg, "provider", "") == "azure-devops"
    lazy_binding = token is None and bool((getattr(prcfg, "token_command", "") or "").strip())
    cached_token = token
    if token is None and not (refresh_binding or lazy_binding):
        cached_token = account_token_for_slug(repo, prcfg)

    def _fetch() -> pc.PRSnapshot:
        nonlocal cached_token
        if refresh_binding:
            current_token = account_token_for_slug(repo, prcfg)
        else:
            if lazy_binding and cached_token is None:
                cached_token = account_token_for_slug(repo, prcfg)
            current_token = cached_token
        return cast(pc.PRSnapshot, configured_snapshot(
            provider, repo, number, prcfg=prcfg, api_base=base, token=current_token,
        ))

    return _fetch


__all__ = [
    "WaitResult",
    "build_fetch",
    "decorate_events",
    "run_wait",
]
