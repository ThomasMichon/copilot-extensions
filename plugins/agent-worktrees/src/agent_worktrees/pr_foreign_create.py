"""Foreign-repo PR creation from an already-pushed branch -- no local
checkout required (``pull-request-capability`` effort, Phase 2d).

New module rather than extending ``pr_ops.py`` (already at its grandfathered
line-count ceiling): the motivating case is a host agent whose worktree never
checked out the target repo at all -- a container, another host, or any
other process already pushed the feature branch there, and the calling
worktree just wants to open the PR and durably own the resulting obligation.
``create_pr``'s own ~400-line local path (squash, push, title derivation from
commit history, branch-reuse semantics) is entirely inapplicable here and
deliberately NOT reused; what IS reused is the same provider dispatch
(``providers.get_provider``/``account_token_for_slug``/``PRScope``) and the
same claim-journal primitive (``pr_ops._ensure_pr_claim``) the local path
already relies on, so both paths converge on identical claim/attribution
semantics rather than growing two divergent implementations.

Always auto-journals a ``pr``-kind claim on the calling worktree itself --
never the manual ``claims add pr`` workaround ``venue-and-claims.md``
documents as today's only path. This is deliberately NOT also appended to the
calling worktree's own ``prs`` list (unlike a PR the worktree's own checkout
opened): the calling worktree never owns this PR's lifecycle in the full
create-pr sense (it has no checkout to push updates from), only the
obligation to see it through -- a claim is the right-sized bookkeeping,
not a full tracked-PR record.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from . import claim_history, config as cfg, obligations, pr_config, pr_ops, tracking
from .codename import is_valid_handle
from .providers import attribution as attr
from .providers import base as providers
from .pr_ops import _ensure_pr_claim

#: Per-provider "this PR is open" vocabulary, normalized to the literal
#: "open" `_ensure_pr_claim`/`tracking.PRRecord` require -- Azure DevOps'
#: own `create_pull()` returns its native `status` value (``"active"``)
#: verbatim, never the cross-provider "open" literal every other provider
#: uses, so an unnormalized ADO PR would silently open unclaimed.
_OPEN_STATE_ALIASES = {"active": "open"}

_INELIGIBLE_CLAIMANT_STATUSES = frozenset({"finalizing", "orphaned", "archived"})


def _claimant_ineligibility_reason(
    worktree_id: str,
    fresh: tracking.WorktreeRecord | None,
    pre_record: tracking.WorktreeRecord | None,
    *,
    require_record: bool,
) -> str | None:
    if require_record and pre_record is None:
        return (
            f"Selected claimant worktree {worktree_id!r} had no tracking record "
            "at entry; refusing qualified foreign PR creation before calling the provider."
        )
    if fresh is None:
        if pre_record is not None or require_record:
            return (
                f"Selected claimant worktree {worktree_id!r} no longer has a "
                "tracking record; refusing foreign PR creation before calling the provider."
            )
        return None
    if pre_record is not None:
        if (fresh.worktree_id, fresh.repo, fresh.branch, fresh.worktree_path) != (
            pre_record.worktree_id, pre_record.repo, pre_record.branch, pre_record.worktree_path,
        ):
            return (
                f"Selected claimant worktree {worktree_id!r} identity changed "
                "before PR creation; reload it before retrying."
            )
        if (
            fresh.machine, fresh.execution_machine, fresh.creation_nonce, fresh.started_at,
        ) != (
            pre_record.machine, pre_record.execution_machine, pre_record.creation_nonce, pre_record.started_at,
        ):
            return (
                f"Selected claimant worktree {worktree_id!r} incarnation changed "
                "before PR creation; reload it before retrying."
            )
    if getattr(fresh, "reaped_at", None):
        return (
            f"Selected claimant worktree {worktree_id!r} is retired/reaped; "
            "refusing foreign PR creation before calling the provider."
        )
    if fresh.status in _INELIGIBLE_CLAIMANT_STATUSES or (
        fresh.kind in tracking.MANAGED_KINDS and fresh.status in {"complete", "completed"}
    ):
        return (
            f"Selected claimant worktree {worktree_id!r} is {fresh.status} "
            "and ineligible to accept a new PR claim; refusing foreign PR "
            "creation before calling the provider."
        )
    return None


def _resolve_reporting_context_unlocked(
    rec_path: Path,
    pre_record: tracking.WorktreeRecord | None,
    repo_name: str,
) -> Any:
    """Resolve or reuse reporting context before acquiring the sidecar lock."""
    if pre_record is not None:
        existing = getattr(pre_record, "_reporting_context", None)
        if existing is not None:
            return existing
    from machine_transport import resolve_local_execution_context
    from . import record_reporting

    try:
        return record_reporting.local_context(rec_path, repo_name)
    except (OSError, ValueError, TypeError, yaml.YAMLError):
        observed = resolve_local_execution_context(
            {},
            hostname=record_reporting._hostname(),
            environment=record_reporting._platform(),
        )
        return record_reporting.UnavailableReportingContext(**vars(observed))


def _revalidate_claimant_before_create(
    rec_path: Path,
    worktree_id: str,
    pre_record: tracking.WorktreeRecord | None,
    *,
    require_record: bool,
    repo_name: str,
) -> str | None:
    """Re-check claimant identity and eligibility at the short record-lock boundary.

    Always resolves reporting context before locking and releases ``_RecordLock``
    before returning so no local lock is ever held across discovery or the
    provider network call.
    """
    if require_record and pre_record is None:
        return _claimant_ineligibility_reason(
            worktree_id, None, pre_record, require_record=require_record,
        )
    if pre_record is None and not require_record and not rec_path.exists():
        return None
    if not rec_path.parent.exists():
        return _claimant_ineligibility_reason(
            worktree_id, None, pre_record, require_record=require_record,
        )
    reporting_context = _resolve_reporting_context_unlocked(rec_path, pre_record, repo_name)
    try:
        with tracking._RecordLock(rec_path, require_sidecar=True):
            fresh = (
                tracking.load_record(rec_path, reporting_context=reporting_context)
                if rec_path.exists() else None
            )
            return _claimant_ineligibility_reason(
                worktree_id, fresh, pre_record, require_record=require_record,
            )
    except TimeoutError:
        return (
            f"Selected claimant worktree {worktree_id!r} record is busy; "
            "refusing foreign PR creation before calling the provider."
        )
    except (OSError, ValueError, KeyError, TypeError, OverflowError, yaml.YAMLError) as exc:
        return (
            f"Selected claimant worktree {worktree_id!r} record could not be "
            f"verified before PR creation: {exc}"
        )


def create_foreign_pr_from_branch(
    worktree_id: str,
    config: cfg.Config,
    *,
    target_repo: str,
    from_branch: str,
    title: str,
    body: str = "",
    base: str | None = None,
    draft: bool = False,
    attribution: bool | None = None,
    new: bool = False,
    publication_origin: str | None = None,
    publication_labels: tuple[str, ...] = (),
    source_workspace: str | None = None,
    expected_head: str | None = None,
) -> dict[str, Any]:
    """Open a PR on ``target_repo`` from ``from_branch`` (already pushed
    there by some other process) and claim it onto ``worktree_id``'s own
    ledger. Returns a result dict shaped like ``create_pr``'s own
    (``url``/``number``/``state``/``pr_opened``/...) on success, or
    ``{"error": "..."}`` on a resolution/provider failure -- never raises for
    an expected failure mode.

    Idempotent by default (``new=False``, matching ``create_pr``'s own
    "safe to re-run" contract): a retry for the SAME ``from_branch`` reuses
    any still-open PR already found there (``result["reused"]``) instead of
    asking the provider to open a duplicate. Pass ``new=True`` to force a
    fresh PR unconditionally.

    ``target_repo`` must already be a DIFFERENT, registered repo (the caller
    is expected to have already rejected ``same_as_active`` -- see
    ``finalize_cli.cmd_create_pr``'s own ``--repo``/``--from-branch`` gating,
    which is this function's only caller today).
    """
    from dataclasses import replace
    from . import pr_publication_labels
    try:
        config = pr_publication_labels.activate(config, publication_origin, publication_labels)
    except ValueError as exc:
        return {"error": str(exc)}
    origin = pr_publication_labels.selected_for_config(config)
    resolution = pr_config.resolve_repo_config_for_slug(config, target_repo)
    if not resolution.resolved:
        return {
            "error": (
                f"'{target_repo}' is not a registered repo this machine can "
                "resolve a PR binding for"
            ),
            "repo": target_repo,
        }
    if resolution.same_as_active:
        return {
            "error": (
                f"'{target_repo}' is this worktree's own active repo -- use "
                "the normal create-pr path (push + open), not --from-branch"
            ),
            "repo": target_repo,
        }

    repo_cfg = resolution.repo_config
    if repo_cfg is None:
        return {
            "error": (
                f"'{target_repo}' is not a registered repo this machine can "
                "resolve a PR binding for"
            ),
            "repo": target_repo,
        }
    prcfg = repo_cfg.pr
    if origin is not None:
        try:
            pr_publication_labels.validate_policy(prcfg, origin)
        except ValueError as exc:
            return {"error": str(exc)}
        prcfg = replace(prcfg, publication_origin=origin, publication_origin_active=True)
    if not prcfg.enabled:
        return {
            "error": (
                f"PR mode is not enabled for '{target_repo}'. That repo's "
                "own config must set pr.enabled: true before anything can "
                "open a PR against it."
            ),
            "repo": target_repo,
        }
    from .providers.shadow_only import (
        ShadowOnlyMutationBlockedError,
        enforce_mutation_allowed,
    )
    try:
        enforce_mutation_allowed(
            "create_pull",
            provider=prcfg.provider,
            shadow_only=bool(getattr(prcfg, "shadow_only", False)),
        )
    except ShadowOnlyMutationBlockedError as exc:
        return {"error": str(exc), "repo": target_repo, "status": "not-attempted"}
    base_branch = base or repo_cfg.default_branch

    if bool(source_workspace) != bool(expected_head):
        return {"error": "--source-workspace and --expected-head must be supplied together.",
                "repo": target_repo}
    if getattr(prcfg, "publication_checks", None) is not None and not source_workspace:
        return {"error": (
            "Configured publication checks require the source worktree and reviewed candidate; "
            "pass --source-workspace and --expected-head for a reachable delegated source."
        ), "repo": target_repo}

    rec_path = cfg.tracking_dir() / f"{worktree_id}.yaml"
    pre_record = tracking.load_record(rec_path) if rec_path.exists() else None

    # Same caller-identity selection `create_pr`'s own local path uses for
    # the raw (non-codename) marker: `machine` from the tracking record
    # itself (never `config.machine`, which is this PROCESS's own machine
    # and can differ from the record's if, e.g., config was resolved
    # cross-machine), and `session` as the latest LIVE session (or, absent
    # one, the latest recorded) from `record.sessions` -- never
    # `parent_session`, which identifies whatever session originally
    # SPAWNED the worktree and may not be the one driving this PR at all.
    machine = pre_record.execution_machine if pre_record else ""
    session = ""
    if pre_record and pre_record.sessions:
        live = [s for s in pre_record.sessions if not s.ended_at]
        session = (live[-1] if live else pre_record.sessions[-1]).session_id
    codename = getattr(pre_record, "codename", "") if pre_record else ""

    # Same tri-state resolution `create_pr`'s own local path uses:
    # `prcfg.source_attribution` (a per-repo "codename" | True | False
    # config value, NOT a bool-only toggle) is the default, overridden only
    # by an explicit `attribution=` argument (today only ever `False`, from
    # `--no-attribution` -- `None` otherwise).
    effective_attribution = (
        prcfg.source_attribution if attribution is None else attribution
    )
    if effective_attribution == "codename":
        from . import identity_marker

        strict_err = identity_marker.preflight_codename_encryption(
            pre_record,
            effective_attribution=effective_attribution,
            source_attribution_configured=prcfg.source_attribution_configured,
            allow_missing_codename=False,
        )
        if strict_err:
            return {"error": strict_err, "repo": target_repo}
        if pre_record is not None and is_valid_handle(codename) and attr.may_publish_codename(
            codename_source=getattr(pre_record, "codename_source", None),
            source_attribution_configured=prcfg.source_attribution_configured,
        ):
            from . import root_chain
            try:
                marker = root_chain.build_codename_marker_with_root(
                    codename, pre_record, config,
                )
            except identity_marker.IdentityMarkerError as exc:
                return {"error": str(exc), "repo": target_repo}
            full_body = attr.append_marker(body or "", marker)
        else:
            full_body = attr.strip_marker(body or "")
    elif effective_attribution is True:
        # `build_marker`'s own `head=` parameter is documented as a commit
        # SHA (the local path passes its own just-pushed squash commit's
        # SHA) -- this no-checkout path never has one verified before the
        # provider call, so it's omitted rather than passing the branch
        # NAME as if it were authoritative SHA metadata.
        marker = attr.build_marker(worktree_id, machine=machine, session=session)
        full_body = attr.append_marker(body or "", marker)
    else:
        full_body = attr.strip_marker(body or "")

    labels = tuple(
        lbl.replace("{machine}", machine) for lbl in (getattr(prcfg, "labels", ()) or ())
    )
    scope = providers.PRScope(
        repo=target_repo, head=from_branch, base=base_branch, title=title,
        body=full_body, api_base=getattr(prcfg, "api_base", "") or "",
        labels=labels, draft=draft,
    )
    evidence = None
    creation_attempted = False
    try:
        provider = providers.get_provider(prcfg.provider)
        token = providers.account_token_for_slug(scope.repo, prcfg)
        reused = False
        pull = None
        if not new:
            # Idempotency (matches `create_pr`'s own contract -- safe to
            # re-run): a retried `--repo/--from-branch` call for the SAME
            # head must reuse any still-open PR rather than asking the
            # forge to open a duplicate (which normally just fails once a
            # head already has an open PR, but is never something to rely
            # on across every provider). `--new`-equivalent callers skip
            # this and always open fresh.
            existing = provider.find_pull_by_head(
                target_repo, from_branch, api_base=scope.api_base, token=token,
            )
            if existing is not None:
                existing_state = _OPEN_STATE_ALIASES.get(existing.state, existing.state) or "open"
                if not tracking._pr_is_terminal(
                    tracking.PRRecord(state=existing_state),
                ):
                    existing_base = getattr(existing, "base_ref", "")
                    if existing_base != base_branch and (
                        existing_base or prcfg.provider == "azure-devops"
                    ):
                        return {"error": "Existing source PR has a different or unknown target base; reconcile that PR.",
                                "repo": target_repo, "number": existing.number, "url": existing.url}
                    pull = existing
                    reused = True
        if pull is None:
            # Deferred until we actually need to open a PR (not just
            # reuse one) -- matching the local path, which only validates
            # the body when it's genuinely about to publish one. Checking
            # this earlier would fail an idempotent retry against a
            # required_body_sections repo even when no new PR would be
            # created at all.
            missing_body = pr_ops.missing_required_body_sections(
                body, prcfg.required_body_sections,
            )
            if missing_body:
                return {
                    "error": (
                        "PR body is missing required non-empty section(s): "
                        + ", ".join(missing_body)
                        + ". Pass --body or --body-file before opening the PR."
                    ),
                    "repo": target_repo,
                }
            if source_workspace and expected_head is not None:
                from . import pr_foreign_checks
                try:
                    evidence = pr_foreign_checks.qualify(
                        source_workspace, target_repo, from_branch, expected_head,
                        repo_cfg, provider, token=token,
                    )
                except ValueError as exc:
                    return {"error": str(exc), "repo": target_repo}
            claimant_err = _revalidate_claimant_before_create(
                rec_path,
                worktree_id,
                pre_record,
                require_record=bool(source_workspace and expected_head is not None),
                repo_name=config.repo_name,
            )
            if claimant_err is not None:
                return {"error": claimant_err, "repo": target_repo}
            creation_attempted = True
            pull = provider.create_pull(scope, token=token)
    except (providers.ProviderError, OSError) as e:
        err_result: dict[str, Any] = {"error": str(e), "repo": target_repo}
        if creation_attempted:
            err_result.update(
                publication_state="unknown", head=from_branch, base=base_branch,
                recovery="Reconcile the existing source PR before retrying; do not force a new PR.",
            )
        return err_result

    normalized_state = _OPEN_STATE_ALIASES.get(pull.state, pull.state) or "open"
    result: dict[str, Any] = {
        "repo": target_repo,
        "url": pull.url,
        "number": pull.number,
        "state": normalized_state,
        # Provider-observed draft state overrides this legacy default below.
        "draft": False if reused else bool(draft),
        "head": from_branch,
        "base": base_branch,
        "pr_opened": True,
        "reused": reused,
    }
    from .pr_metadata import include_publication_metadata
    include_publication_metadata(
        result, pull, requested_draft=draft,
        require_draft_observation=prcfg.provider == "azure-devops",
    )
    if evidence is not None:
        from . import pr_foreign_checks
        result["publication_checks"] = pr_foreign_checks.after_create(
            evidence, target_repo, repo_cfg, provider, token=token,
        )

    claimed_ref = None
    claim_worktree_id = worktree_id
    claim_machine = ""
    claim_project = ""
    try:
        # Lock only the load/mutate/save window -- RIGHT BEFORE the claim
        # read-modify-write, not the pre-network-call snapshot above, so a
        # concurrent CLI's own claim/settle in the gap while this function
        # awaited the provider can't be silently clobbered by saving a
        # stale copy. `claim_history.record_pr_event` runs AFTER this
        # block, never inside it: it takes its own separate filesystem
        # lock and does real I/O, and holding this worktree's record lock
        # across that risks starving a concurrent `require_sidecar=True`
        # updater into a timeout.
        post_reporting_context = _resolve_reporting_context_unlocked(
            rec_path, pre_record, config.repo_name,
        )
        with tracking._RecordLock(rec_path, require_sidecar=True):
            record = (
                tracking.load_record(rec_path, reporting_context=post_reporting_context)
                if rec_path.exists() else None
            )
            if record is None:
                raise FileNotFoundError(f"no tracking record for {worktree_id!r}")
            target_pr = tracking.PRRecord(
                repo=target_repo, number=pull.number, url=pull.url,
                state=normalized_state,
            )
            # `_ensure_pr_claim` returns ``None`` for TWO different cases --
            # a genuine failure (the owner is frozen/finalizing), and an
            # idempotent no-op (the claim is ALREADY active, so there is
            # nothing new to journal). Conflating them would report
            # `claimed: false` + a bogus "not claimed" warning on a retry
            # whose ledger was already perfectly correct. `claimed_ref` is
            # kept ONLY to decide whether a NEW history event is warranted;
            # whether the PR is claimed at all is checked independently.
            claimed_ref = _ensure_pr_claim(record, target_pr)
            tracking.save_record(record)
            claim_worktree_id, claim_machine, claim_project = (
                record.worktree_id, record.execution_machine, record.repo,
            )
            is_claimed = any(
                c.ref == pull.url and c.kind == "pr" and c.state == obligations.ACTIVE
                for c in record.resources
            )
        result["claimed"] = is_claimed
        if not is_claimed:
            result["claim_warning"] = "PR not claimed (owner worktree is frozen)."
    except FileNotFoundError:
        result["claimed"] = False
        result["claim_warning"] = (
            f"no tracking record found for worktree {worktree_id!r} -- PR "
            "opened but not claimed; run `claims add pr` manually"
        )
    except Exception as e:
        # The PR already exists on the provider by this point -- a
        # claim-persistence failure must never read as the create itself
        # failing (there is nothing left to roll back). Degrade to a
        # warning with a concrete manual recovery command instead.
        result["claimed"] = False
        result["claim_warning"] = (
            f"PR opened ({pull.url}), but claiming it onto worktree "
            f"{worktree_id!r} failed: {e}. Run `agent-worktrees claims "
            f"add pr {pull.url} --worktree {worktree_id}` manually."
        )
    if claimed_ref:
        claim_history.record_pr_event(
            claimed_ref, worktree_id=claim_worktree_id,
            machine=claim_machine, event="claimed", project=claim_project,
        )
    label_status = pr_publication_labels.reconcile(
        provider, target_repo, pull.number, origin, api_base=prcfg.api_base, token=token,
    )
    if label_status is not None:
        result["publication_labels"] = label_status
    return result
