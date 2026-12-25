"""``pr-merge`` -- signal merge consent on an approved PR (apply the label).

The provider-generic port of the multi-machine system ``tools/pr-consent`` script.  The
author, after seeing an approval, runs ``pr-merge`` to **consent** to the merge;
this applies the repo's configured merge-consent label (multi-machine system:
``auto-merge``), which is the signal the review gate acts on.  It NEVER merges
anything itself -- it only applies the label; the gate still decides.

Two modes, both driven by the same pure classifier (:func:`pr_contract.classify_state`):

- **single PR** (the author path): classify one PR and, if eligible, apply the
  consent label.
- **sweep** (``--all``, the transition-helper carryover): classify every open PR
  and apply the label to each eligible one, optionally looping.

The merge-consent vocabulary is a multi-machine system **binding** on ``PRConfig``
(``automerge_label`` / ``hold_labels`` / ``wip_title_prefixes``); with no binding
the verb is a no-op ("no auto-merge label configured"), never a crash.  Eligibility
also requires the PR to target the repo's default branch.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from . import pr_contract as pc
from .pr_consent import consent_argv, consent_command
from .pr_occupancy import occupancy_from_readiness, occupancy_from_state
from .providers import account_token_for_slug, get_provider


def _binding(prcfg: Any) -> dict[str, Any]:
    """Extract the review-vocabulary binding kwargs from a PRConfig."""
    return {
        "automerge_label": getattr(prcfg, "automerge_label", "") or "",
        "hold_labels": tuple(getattr(prcfg, "hold_labels", ()) or ()),
        "wip_title_prefixes": tuple(getattr(prcfg, "wip_title_prefixes", ()) or ()),
        "approval_required": bool(getattr(prcfg, "approval_required", True)),
        "allow_stale_approval": bool(getattr(prcfg, "allow_stale_approval", False)),
        "dismiss_stale_reviews": getattr(prcfg, "dismiss_stale_reviews", None),
    }


def classify_pr(
    snap: pc.PRSnapshot,
    prcfg: Any,
    *,
    tracked_head_sha: str = "",
    head_observed_at: str = "",
) -> pc.PRState:
    """Classify a snapshot against the repo's merge-consent binding."""
    return pc.classify_state(
        snap,
        **_binding(prcfg),
        stale_approval_head_sha=tracked_head_sha,
        stale_approval_head_observed_at=head_observed_at,
    )


def _decide(
    snap: pc.PRSnapshot,
    prcfg: Any,
    *,
    default_branch: str = "",
    tracked_head_sha: str = "",
    head_observed_at: str = "",
) -> tuple[pc.PRState, str, str]:
    """Return ``(state, action, reason)`` incl. the default-branch guard.

    The default-branch check is a ``pr-merge`` policy (consent only PRs targeting
    the repo's default branch), layered over the pure classifier so a PR aimed at
    a side branch is skipped even if otherwise eligible.
    """
    state = classify_pr(
        snap,
        prcfg,
        tracked_head_sha=tracked_head_sha,
        head_observed_at=head_observed_at,
    )
    if default_branch and snap.base_ref and snap.base_ref != default_branch:
        return state, "skip", f"base {snap.base_ref!r} != {default_branch!r}"
    return state, state.consent_action, state.reason


def merge_one(
    prcfg: Any,
    repo: str,
    number: int,
    *,
    api_base: str = "",
    token: str | None = None,
    apply: bool = False,
    default_branch: str = "",
    tracked_head_sha: str = "",
    head_observed_at: str = "",
    provider: Any = None,
) -> dict[str, Any]:
    """Classify PR ``number`` and, if eligible and ``apply``, apply the label.

    Returns a per-PR decision dict: ``{pr, action, reason, title, applied?,
    error?}``.  ``action`` is ``apply`` / ``already`` / ``skip`` (from the
    classifier + default-branch guard).  With ``apply=False`` it is a dry-run
    (classification only).
    """
    provider_name = getattr(prcfg, "provider", "gitea") or "gitea"
    if apply:
        from .providers.shadow_only import enforce_mutation_allowed

        enforce_mutation_allowed(
            "pr_merge",
            provider=provider_name,
            shadow_only=bool(getattr(prcfg, "shadow_only", False)),
        )
    provider = provider or get_provider(provider_name)
    base = (api_base or getattr(prcfg, "api_base", "") or "").strip()
    tok = token if token is not None else account_token_for_slug(repo, prcfg)

    snap = provider.get_snapshot(repo, number, api_base=base, token=tok)
    state, action, reason = _decide(
        snap,
        prcfg,
        default_branch=default_branch,
        tracked_head_sha=tracked_head_sha,
        head_observed_at=head_observed_at,
    )
    row: dict[str, Any] = {
        "pr": number, "action": action, "reason": reason, "title": snap.title,
        "verdict": state.verdict, "merge_state": state.merge_state,
        "approval_stale": state.approval_stale,
        "approval_stale_authorized": state.approval_stale_authorized,
        "occupancy": occupancy_from_state(state),
    }

    def _result(current: pc.PRSnapshot) -> dict[str, Any]:
        readiness = pc.merge_readiness(
            current, **_binding(prcfg),
            stale_approval_head_sha=tracked_head_sha,
            stale_approval_head_observed_at=head_observed_at,
        )
        readiness["reason"] = row["reason"]
        if row["action"] != readiness["consent_action"]:
            readiness.update(
                consent_action=row["action"], needs_consent=False,
                eligible=False, clear_to_merge=False, reason=row["reason"],
            )
        if row.get("applied"):
            readiness.update(
                consent_present=True, consent_action="already",
                needs_consent=False, eligible=False,
                reason="merge consent applied; the review gate still decides",
            )
        if readiness["needs_consent"]:
            readiness["consent_command"] = consent_command(repo, number)
            readiness["consent_argv"] = consent_argv(repo, number)
        row["merge"] = occupancy_from_readiness(readiness)
        row["occupancy"] = row["merge"]["occupancy"]
        return row

    if action == "apply" and apply:
        confirm = provider.get_snapshot(repo, number, api_base=base, token=tok)
        confirmed_state, confirmed_action, confirmed_reason = _decide(
            confirm,
            prcfg,
            default_branch=default_branch,
            tracked_head_sha=tracked_head_sha,
            head_observed_at=head_observed_at,
        )
        if (
            confirm.head_sha != snap.head_sha
            or confirm.updated_at != snap.updated_at
        ):
            row.update(
                action="skip",
                reason="PR changed while merge consent was being prepared; retry",
                verdict=confirmed_state.verdict,
                merge_state=confirmed_state.merge_state,
                approval_stale=confirmed_state.approval_stale,
                approval_stale_authorized=(
                    confirmed_state.approval_stale_authorized
                ),
                occupancy=occupancy_from_state(confirmed_state),
            )
            return _result(confirm)
        if confirmed_action != "apply":
            row.update(
                action=confirmed_action,
                reason=confirmed_reason,
                verdict=confirmed_state.verdict,
                merge_state=confirmed_state.merge_state,
                approval_stale=confirmed_state.approval_stale,
                approval_stale_authorized=(
                    confirmed_state.approval_stale_authorized
                ),
                occupancy=occupancy_from_state(confirmed_state),
            )
            return _result(confirm)
        # "Request auto-complete" is the first-class concept; the provider
        # decides how (gitea/github apply the automerge_label; ADO sets native
        # auto-complete). Applying the label is an implementation detail here.
        err = provider.request_auto_complete(
            repo, number, api_base=base, token=tok,
            automerge_label=_binding(prcfg)["automerge_label"],
            squash=getattr(prcfg, "squash", True),
            delete_source_branch=getattr(prcfg, "delete_source_branch", True),
            bypass_policy=getattr(prcfg, "bypass_policy", False),
            bypass_reason=getattr(prcfg, "bypass_reason", ""),
        )
        if err:
            row["applied"] = False
            row["error"] = err
        else:
            row["applied"] = True
    return _result(snap)


def sweep_once(
    prcfg: Any,
    repo: str,
    *,
    api_base: str = "",
    token: str | None = None,
    apply: bool = False,
    only: int | None = None,
    default_branch: str = "",
    provider: Any = None,
) -> dict[str, Any]:
    """One classification pass over the open PRs (or a single ``only`` PR).

    Returns a summary ``{repo, open, eligible, applied, failed, apply,
    decisions}``.  Mirrors the multi-machine system ``pr-consent`` summary shape.
    """
    provider_name = getattr(prcfg, "provider", "gitea") or "gitea"
    if apply:
        from .providers.shadow_only import enforce_mutation_allowed

        enforce_mutation_allowed(
            "pr_merge",
            provider=provider_name,
            shadow_only=bool(getattr(prcfg, "shadow_only", False)),
        )
    provider = provider or get_provider(provider_name)
    base = (api_base or getattr(prcfg, "api_base", "") or "").strip()
    tok = token if token is not None else account_token_for_slug(repo, prcfg)

    if only is not None:
        numbers: tuple[int, ...] = (only,)
    else:
        numbers = provider.list_open_pulls(repo, api_base=base, token=tok)

    decisions: list[dict[str, Any]] = []
    applied = failed = eligible = 0
    for number in numbers:
        row = merge_one(
            prcfg, repo, number, api_base=base, token=tok, apply=apply,
            default_branch=default_branch, provider=provider,
        )
        if row["action"] == "apply":
            eligible += 1
            if apply:
                if row.get("applied"):
                    applied += 1
                else:
                    failed += 1
        decisions.append(row)
    return {
        "repo": repo, "open": len(numbers), "eligible": eligible,
        "applied": applied, "failed": failed, "apply": apply, "decisions": decisions,
    }


def run_sweep(
    prcfg: Any,
    repo: str,
    *,
    api_base: str = "",
    token: str | None = None,
    apply: bool = False,
    loop: bool = False,
    interval: float = 30.0,
    max_passes: int = 0,
    default_branch: str = "",
    provider: Any = None,
    sleep: Callable[[float], None] | None = None,
    on_pass: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Run one sweep, or loop until no eligible PRs remain (``loop=True``).

    ``max_passes`` (0 = unbounded) caps the loop.  Returns the last pass summary.
    Transient provider errors during a pass propagate (the caller decides); this
    keeps the sweep honest rather than silently masking a broken backend.
    """
    import time as _time

    sleep = sleep or _time.sleep
    provider = provider or get_provider(getattr(prcfg, "provider", "gitea") or "gitea")
    passes = 0
    summary: dict[str, Any] = {}
    while True:
        summary = sweep_once(
            prcfg, repo, api_base=api_base, token=token, apply=apply,
            default_branch=default_branch, provider=provider,
        )
        passes += 1
        if on_pass is not None:
            on_pass(summary)
        if not loop:
            break
        # Stop when nothing remains to apply (or we hit the pass cap).
        if summary["eligible"] == 0 or (max_passes and passes >= max_passes):
            break
        sleep(interval)
    return summary


__all__ = [
    "classify_pr",
    "merge_one",
    "run_sweep",
    "sweep_once",
]
