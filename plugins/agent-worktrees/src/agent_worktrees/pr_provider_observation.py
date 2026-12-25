"""Read a tracked PR from its provider outside any record lock, then persist the answer under a short one.

:func:`observe_pr` only reads (Git and the provider, never the record's lock), so a caller that
must hold a record lock to persist -- finalization -- reads first and persists second with
:func:`persist_active_prs`, which re-checks each PR's authority before it writes."""

from __future__ import annotations

from typing import NamedTuple

from .config import Config, PRConfig
from .providers.base import PullResult
from .tracking import PRRecord, WorktreeRecord


class Observation(NamedTuple):
    """The provider's answer for one tracked PR, and the policy it was read with."""

    state: str
    resolved: str
    provider_terminal: bool
    pull: PullResult
    policy: PRConfig


def observe_pr(record: WorktreeRecord, active: PRRecord | None, config: Config) -> Observation | None:
    """The provider's answer for *active*; ``None`` when it needs none or cannot be trusted or read."""
    from . import pr_ops

    if active is None or not pr_ops._pr_needs_reconcile(record, active):
        return None
    from .pr_ado_read_binding import tracked_read_target

    target = tracked_read_target(active, config.default_repo, record.repo or "")
    if not target:
        # Unresolvable, or not provably this PR at the configured provider and
        # authority: keep the local state rather than confirm an unrelated PR.
        return None
    provider, target_repo, policy = target
    api_base = getattr(policy, "api_base", "") or ""
    try:
        from . import providers

        token = providers.account_token_for_slug(target_repo, policy)
        pull = provider.get_pull(
            target_repo, active.number, api_base=api_base, token=token,
        )
    except Exception:
        # Provider unconfigured/unreachable -- keep the local state rather than
        # guessing.  (Conservative: an unverifiable open PR is still iterated.)
        return None
    state = (pull.state or "").strip().lower()
    # ``merged`` is authoritative: a squash-merged PR reports state="closed" on
    # some providers, so prefer it -- the record should say the work actually
    # *landed* (not merely "closed"), which is what drives the post-merge
    # pull-forward recommendation in :func:`pr_status`.
    if pull.merged:
        resolved = "merged"
    elif state in ("merged", "closed"):
        resolved = state
    elif state == "open":
        resolved = ""
    else:
        return None

    provider_terminal = resolved in ("merged", "closed")
    # Zombie self-heal (#1375/#1703): the provider says non-terminal, but if the
    # PR's head is already contained in the base branch its content has merged --
    # heal to ``merged``. Definite-only: an unknown/False result leaves it open.
    if not resolved and active.state != "closed" and pull.head_sha and pull.base_ref:
        try:
            contained = provider.head_contained_in_base(
                target_repo, pull.base_ref, pull.head_sha,
                api_base=api_base, token=token,
            )
        except Exception:
            contained = None
        if contained is True:
            resolved = "merged"

    if active.state == "merged" and not provider_terminal:
        return None
    return Observation(state, resolved, provider_terminal, pull, policy)


def observe_active_prs(
    record: WorktreeRecord | None, config: Config,
) -> list[tuple[PRRecord, Observation]]:
    """Each tracked PR of *record* paired with the provider's answer for it."""
    from .pr_ado_read_binding import remote_snapshots

    if record is None:
        return []
    with remote_snapshots():
        return [(pr, seen) for pr in list(record.prs) if (seen := observe_pr(record, pr, config)) is not None]


def persist_active_prs(
    fresh: WorktreeRecord, observed: list[tuple[PRRecord, Observation]], *, best_effort: bool = False,
) -> None:
    """Persist *observed* onto *fresh*, a PR only if its authority is still the one that was read."""
    from . import pr_ops, pr_publication_state, pr_publish

    for seen_pr, seen in observed:
        live = pr_publish._publication_pr(fresh, seen_pr)
        if live is None or pr_publication_state.authority(live) != pr_publication_state.authority(seen_pr):
            continue
        if pr_ops._pr_needs_reconcile(fresh, live):
            pr_ops._persist_observed_pr(fresh, live, seen, best_effort=best_effort)
