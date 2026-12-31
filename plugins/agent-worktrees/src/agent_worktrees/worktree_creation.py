"""Worktree-creation core: the paired-knowledge carve and ``_create_worktree_core``.

Componentized out of ``__main__.py``'s launch core (module-size split,
``module-componentization-discipline`` effort). This owns the full "create a
new worktree" side-effect sequence -- codename allocation, owner-claim
journaling, the git worktree/branch/tracking-record write, and the paired
citadel knowledge-repo carve (#957) -- used by ``create``/``run``/``embody``'s
new-worktree path and by the registrar/pool declaration flow.

``__main__.py`` stays the compatibility/composition root: it imports and
re-exports every name defined here (several sibling modules --
``resolve_launch_cli.py``, ``worktree_ops_cli.py`` -- already call
``_create_worktree_core`` via their own ``_core()`` proxy) so every existing
caller and every test's ``monkeypatch.setattr(m, "<name>", ...)`` keep working
unchanged. Cross-calls use ``_core()`` (the live ``__main__`` module), preserving
the existing monkeypatch seams for launch planning, preflight and serialization.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
import os
import secrets
import sys
import uuid
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any, cast

from lazy_cli_dispatch import self_override as _self_override
from agent_procutil.owned_process import OwnedCleanupError

from . import (
    activity, application_admission, codename_tracking, config as cfg, creation_diagnostics,
    git_ops, job_orchestration_cli, local_cache_refresh, paired_knowledge_publication,
    paired_retained_checkout, permissions, profile_assignment,
    session_id_allocation, session_model_state, state_root as state_root_mod, tracking,
    tracking_write,
)
from .launch_progress import step
from .worktree_naming import pair_stub
from .creation_allocation import AdmittedAllocation, creation_parameters
from .creation_failures import LaunchSeedStagingFailure as LaunchSeedStagingFailure
from .creation_identity import IdentityMode, new_machine_identity, require_same_machine_identity, validate_mode

_stamp_and_compose_paired_knowledge = paired_knowledge_publication.stamp_and_compose
from .worktree_machine_identity import WorktreeMachineIdentity
from .receiving_allocation import ReceivingAllocation
from .creation_owner_claim import _journal_owner_reciprocal_claim as _journal_owner_reciprocal_claim
from .creation_contracts import (
    ConfigPlatform, CreationCleanupContext, CreationIntent, CreationRecordOptions,
    ReceivingCreationOptions, TrackingCreation,
)
from .launch_preflight import LaunchPreflight


def _core() -> ModuleType:
    from . import __main__ as core

    return core


def _paired_knowledge_allocation_preflight(config: cfg.Config) -> None:
    """Preflight the paired-knowledge codename-allocation policy with NO
    side effect (round-6 review finding).

    Mirrors the same is-this-a-bound-worktree-class-stateless-harness
    resolution `_carve_paired_knowledge` performs, purely to decide
    whether that function's eventual allocation would be policy-blocked
    -- so `_create_worktree_core` can call this BEFORE it creates the
    harness's own worktree/branch/record, closing the gap where a
    paired-knowledge policy violation only surfaced after those harness
    side effects already existed (with no rollback).

    Raises :class:`codename_tracking.CodenameAttributionPolicyError` on a
    genuine policy violation. Any OTHER failure (state-root resolution,
    config load, an unregistered knowledge repo) is swallowed -- this is
    advisory-only pre-validation; `_carve_paired_knowledge`'s own
    preflight and second (lock-held) revalidation remain the actual
    fail-closed gate for the allocation itself.
    """
    if os.environ.get("AGENT_WORKTREES_NO_PAIR"):
        return
    try:
        res = state_root_mod.resolve_state_root(config)
    except Exception:
        return
    if not (res.requires_external and res.bound and res.path):
        return

    from . import repos as repos_mod

    entry = repos_mod.find_repo(res.repo)
    is_worktree_class = entry is not None and repos_mod.normalize_class(entry.repo_class) in (
        "worktree", "knowledge",
    )
    if not is_worktree_class:
        return
    try:
        knowledge_config = cfg.load_config(project=res.repo)
        knowledge_policy_kwargs = codename_tracking.allocation_policy_kwargs_for_repo(
            knowledge_config
        )
    except Exception:
        return
    codename_tracking.check_allocation_policy(**knowledge_policy_kwargs)


def _carve_paired_knowledge(
    config: cfg.Config,
    *,
    harness_id: str,
    timestamp: str | None,
    suffix: str,
    plat: str,
    plat_short: str,
    machine_identity: WorktreeMachineIdentity | None = None,
    legacy_machine: str | None = None,
    revalidate_creation: Callable[[], None] | None = None,
    retained_pair_path: Path | None = None,
    prepared_source: tuple[str, str, str, git_ops.WorktreeBaseResult] | None = None,
    retained_branch_head: str | None = None,
    origin: tracking.WorktreeOrigin | None = None,
    interface: tracking.WorktreeInterface | None = None,
    dispatch_attempt: tracking.DispatchAttempt | None = None,
) -> dict[str, Any] | None:
    """Allocate and cross-stamp the stateless harness's bound companion.

    A worktree-capable companion receives a branch, record, codename and
    reciprocal owner reference; other classes retain anchor-kind pairing.
    Disabled, unbound or inapplicable pairing returns ``None``.

    ``prepared_source`` binds the prepared anchor/remote/default branch so
    recovery can fetch before record locks. Otherwise preparation runs here.
    The optional callback revalidates before effects and under the codename lock.

    Return the harness's ``pair_*`` stamp for its canonical publication and
    composition tail. Allocation errors propagate to the caller, which retains
    responsibility for any partial effects.
    """
    core = _core()
    if os.environ.get("AGENT_WORKTREES_NO_PAIR"):
        return None
    try:
        res = state_root_mod.resolve_state_root(config)
    except Exception:
        return None
    if not (res.requires_external and res.bound and res.path):
        return None
    if revalidate_creation is not None:
        revalidate_creation()

    from . import repos as repos_mod

    knowledge_name = res.repo
    knowledge_anchor = res.path
    pair_id = pair_stub(harness_id, timestamp, suffix)
    execution_machine = (
        machine_identity.execution_machine if machine_identity is not None else legacy_machine or config.machine
    )
    tracking_creation = cast(TrackingCreation, tracking)
    harness_ref = tracking_creation.format_claim_ref(execution_machine, config.repo_name or "?", harness_id)
    entry = repos_mod.find_repo(knowledge_name)
    is_worktree_class = entry is not None and repos_mod.normalize_class(entry.repo_class) in (
        "worktree", "knowledge",
    )
    remote = git_ops.resolve_remote_name(
        (entry.remote or "origin") if entry else "origin",
        cwd=knowledge_anchor,
    )
    default_branch = (entry.default_branch or "main") if entry else "main"
    if retained_branch_head is not None:
        paired_retained_checkout.require_head(retained_branch_head)
        if revalidate_creation is None or retained_pair_path is None:
            raise ValueError("retained companion adoption requires existing-task recovery admission")
        prepared = None
    elif prepared_source is not None:
        if prepared_source[:3] != (knowledge_anchor, remote, default_branch):
            raise ValueError("prepared companion repository policy changed before allocation")
        prepared = prepared_source[3]
    else:
        prepared = core._prepare_worktree_source(
            knowledge_anchor,
            remote=remote,
            default_branch=default_branch,
            fast_forward_anchor=getattr(config, "auto_fast_forward", True),
            label=f"paired knowledge repo '{knowledge_name}'",
        )

    if not is_worktree_class:
        # Non-worktree-class knowledge -> operate on the anchor (no 2nd carve).
        local_cache_refresh.prepare_checkout_overlay(knowledge_anchor, lock_timeout=30.0)
        anchor_ref = tracking_creation.format_claim_ref(
            execution_machine,
            knowledge_name,
            os.path.basename(knowledge_anchor.rstrip("/\\")) or "anchor",
        )
        print(
            f"Paired knowledge repo '{knowledge_name}' is not worktree-class; "
            f"pairing at its anchor (no separate worktree).",
            file=sys.stderr,
        )
        return {
            "pair_id": pair_id, "pair_role": "harness", "pair_ref": anchor_ref,
            "pair_kind": "anchor",
        }

    # Worktree-class knowledge -> carve its paired worktree.
    knowledge_id = f"{harness_id}-k"
    knowledge_branch = f"worktree/{knowledge_id}"
    from . import paired_allocation_location

    knowledge_wt_root, original_path = paired_allocation_location.receiver_root(
        config, harness_id, res, retained_pair_path,
    )
    knowledge_wt_path = str(Path(knowledge_wt_root) / knowledge_id)
    knowledge_ref = tracking_creation.format_claim_ref(execution_machine, knowledge_name, knowledge_id)
    knowledge_tracking_path = cfg.project_dir(knowledge_name) / "worktrees"

    # pr-attribution-codenames Phase 2 (#2838): assign the paired knowledge worktree's own
    # codename (scoped to its own project's tracking directory and wordlist, not a share of
    # the harness's) BEFORE the git worktree/branch is created -- an allocation failure (an
    # exhausted finite configured wordlist) must never leave an orphaned checkout with no
    # tracking record. Assignment + the eventual record-write share one allocation lock
    # (see codename_tracking.py) so a concurrent carve can never pick the same candidate.
    #
    # codename-attribution-by-default (round-10/11 findings): the allocation-policy check
    # below is deliberately OUTSIDE this config-load try/except -- an earlier design had it
    # inside, where a bare `except Exception` swallowed the policy violation into a silent
    # `knowledge_wordlist = None` fallback, letting this path allocate a codename (with
    # codename_source="built-in") for exactly the custom-wordlist/unconfigured-
    # source_attribution repo the policy exists to block. A config-load failure degrades
    # ONLY the wordlist resolution (matching this function's existing fail-safe posture);
    # it never silently authorizes an otherwise-blocked allocation.
    try:
        knowledge_config = cfg.load_config(project=knowledge_name)
        knowledge_wordlist = codename_tracking.wordlist_for_repo(knowledge_config)
        knowledge_policy_kwargs = codename_tracking.allocation_policy_kwargs_for_repo(
            knowledge_config
        )
    except Exception:
        knowledge_wordlist = None
        knowledge_policy_kwargs = {
            "codename_source": "built-in", "pr_enabled": False,
            "source_attribution_configured": False,
        }

    # Preflight (round-12/13 finding): validate BEFORE any side effect this
    # function performs (worktree, branch, or record) -- the `create` flow
    # already persisted the HARNESS worktree/branch/record before calling
    # this function, so failing here does not roll those back (no rollback
    # protocol is implemented; see the second revalidation below for the
    # orphan-naming backstop).
    codename_tracking.check_allocation_policy(**knowledge_policy_kwargs)

    with codename_tracking.allocation_lock(knowledge_tracking_path):
        # Second revalidation (round-13/14 finding, sharpened by a PR
        # #3037 review finding) immediately before the first side effect
        # below -- RECOMPUTES the policy kwargs from a freshly-loaded
        # config, never reuses the pre-lock snapshot above: a config
        # change landing in the window between the preflight and this
        # point must be observed here, or the "shrinks the TOCTOU window"
        # claim is hollow (the earlier code re-checked the SAME stale
        # values, which can never disagree with themselves). If hit, the
        # harness worktree/branch created by the caller before this
        # function ran is now orphaned (no automatic rollback) -- name it
        # explicitly so the operator can remove it.
        try:
            fresh_knowledge_config = cfg.load_config(project=knowledge_name)
            fresh_policy_kwargs = codename_tracking.allocation_policy_kwargs_for_repo(
                fresh_knowledge_config
            )
            knowledge_wordlist = codename_tracking.wordlist_for_repo(
                fresh_knowledge_config
            )
        except Exception:
            # PR #3037 review finding: a reload failure here must NEVER
            # silently fall back to the pre-lock snapshot -- if config
            # changed from an explicit opt-in to an unconfigured custom
            # wordlist in the interval, reusing the (permissive) stale
            # snapshot would still authorize an allocation the fresh state
            # would have blocked. Degrade to the conservative,
            # ALWAYS-non-authorizing state instead (never the reverse):
            # unconditionally forces `check_allocation_policy` to raise,
            # so a transient reload failure fails the operation closed
            # rather than silently authorizing it.
            fresh_policy_kwargs = {
                "codename_source": "custom", "pr_enabled": True,
                "source_attribution_configured": False,
            }
        try:
            codename_tracking.check_allocation_policy(**fresh_policy_kwargs)
        except codename_tracking.CodenameAttributionPolicyError as exc:
            harness_worktree_path = str(
                Path(config.default_repo.worktree_root) / harness_id
            )
            raise codename_tracking.CodenameAttributionPolicyError(
                f"{exc} A harness worktree/branch was already created "
                "before this policy violation was detected and is left in "
                f"place (no automatic rollback): worktree="
                f"{harness_worktree_path!r} branch={f'worktree/{harness_id}'!r}. "
                "Remove it manually with `git worktree remove` if unwanted."
            ) from exc
        if revalidate_creation is not None:
            revalidate_creation()
        paired_allocation_location.require_receiver_root(
            res, knowledge_wt_root, retained=original_path is not None,
        )
        knowledge_codename = session_id_allocation.knowledge_codename(
            harness_id, knowledge_tracking_path, knowledge_wordlist
        )

        Path(knowledge_wt_root).mkdir(parents=True, exist_ok=True)
        print(
            f"Creating paired knowledge worktree on branch {knowledge_branch}...",
            file=sys.stderr,
        )
        if retained_branch_head is not None:
            paired_retained_checkout.adopt(
                knowledge_anchor, knowledge_wt_path, knowledge_branch, retained_branch_head,
            )
        else:
            assert prepared is not None
            create_checkout = paired_retained_checkout.create if prepared_source is not None else git_ops.create_worktree
            create_checkout(
                knowledge_anchor,
                knowledge_wt_path,
                knowledge_branch,
                prepared.start_point,
            )

        tracking_creation.create_new_record(
            worktree_id=knowledge_id,
            branch=knowledge_branch,
            worktree_path=knowledge_wt_path,
            repo=knowledge_name,
            machine=machine_identity.machine if machine_identity is not None else execution_machine,
            platform_name=plat,
            machine_identity=machine_identity,
            tracking_path=knowledge_tracking_path,
            origin=origin,
            interface=interface,
            dispatch_attempt=dispatch_attempt,
            pair_id=pair_id,
            pair_role="knowledge",
            pair_ref=harness_ref,
            pair_kind="worktree",
            owner_ref=harness_ref,
            codename=knowledge_codename,
            codename_source=fresh_policy_kwargs["codename_source"],
        )
    permissions.ensure_trusted_folder(knowledge_wt_path)
    local_cache_refresh.prepare_checkout_overlay(knowledge_wt_path, lock_timeout=30.0)
    # Permission cloning remains independent from folder trust.
    try:
        permissions.clone_permissions(knowledge_anchor, knowledge_wt_path)
        permissions.ensure_extension_permission_approvals(knowledge_wt_path)
    except Exception:
        pass
    activity.log_event(
        "paired_knowledge_worktree_created",
        worktree_id=knowledge_id,
        branch=knowledge_branch,
    )
    return {
        "pair_id": pair_id, "pair_role": "harness", "pair_ref": knowledge_ref,
        "pair_kind": "worktree",
    }


@step("Synchronizing repository source")
def _prepare_worktree_source(
    anchor: str | Path,
    *,
    remote: str,
    default_branch: str,
    fast_forward_anchor: bool,
    label: str,
) -> git_ops.WorktreeBaseResult:
    """Prepare one source checkout and report degraded freshness honestly."""
    print(f"Fetching latest from {remote} for {label}...", file=sys.stderr)
    prepared = git_ops.prepare_worktree_base(
        anchor,
        remote=remote,
        default_branch=default_branch,
        fast_forward_anchor=fast_forward_anchor,
    )
    if prepared.fetch_error:
        outcome = (
            f"policy refresh failed for {label}; using refreshed"
            if prepared.fetched else f"fetch failed for {label}; using last-known"
        )
        print(
            f"Note: {outcome} '{prepared.start_point}' ({prepared.fetch_error}).",
            file=sys.stderr,
        )
    if prepared.anchor.updated:
        print(
            f"Fast-forwarded {label} anchor by {prepared.anchor.behind} commit(s).",
            file=sys.stderr,
        )
    elif prepared.anchor.reason in {
        "dirty",
        "ahead",
        "diverged",
        "detached",
        "non-default-branch",
        "ff-failed",
    }:
        print(
            f"Note: {label} anchor is {prepared.anchor.reason}; left untouched.",
            file=sys.stderr,
        )
    if prepared.start_point != f"{remote}/{default_branch}":
        print(
            f"Note: '{remote}/{default_branch}' not available for {label}; "
            f"branching from '{prepared.start_point}' instead.",
            file=sys.stderr,
        )
    return prepared


def _creation_parent_session(
    explicit: str | None,
    *,
    inherit_ambient: bool,
) -> str | None:
    if explicit is not None:
        return explicit
    if inherit_ambient:
        return os.environ.get("COPILOT_AGENT_SESSION_ID") or None
    return None


def _complete_created_pair(
    config: cfg.Config, record: tracking.WorktreeRecord, *,
    timestamp: str | None, suffix: str, no_pair: bool,
) -> bool:
    """Use the same deterministic companion identity on creation and recovery."""
    from .creation_pair_completion import complete_created_pair

    core = _core()
    return complete_created_pair(
        config, record, timestamp=timestamp, suffix=suffix, no_pair=no_pair,
        carve=core._carve_paired_knowledge, stamp=core._stamp_and_compose_paired_knowledge,
    )


@tracking_write.foreground_completion()
def _create_worktree_core(
    config: cfg.Config,
    *,
    profile: cfg.CopilotProfile | None = None,
    profile_is_explicit: bool = True,
    no_mux: bool = False,
    kind: tracking.WorktreeKind = "session",
    owner: str | None = None,
    interface: tracking.WorktreeInterface | None = None,
    origin: tracking.WorktreeOrigin | None = None,
    name: str | None = None,
    parent_session: str | None = None,
    inherit_parent_session: bool = True,
    caller_worktree: str | None = None,
    owner_ref: str | None = None,
    dispatch_attempt: dict[str, object] | None = None,
    launch_preflight: LaunchPreflight | None = None,
    recovery: bool = False,
    bound_agent: str | None = None,
    sparse_paths: list[str] | None = None,
    sparse_mode: str | None = None, sparse_spec: Any = None,
    no_pair: bool = False,
    defer_projections: bool = False,
    pending_seed: str | None = None,
    pending_seed_id: str | None = None,
    allocation: tuple[str, str] | None = None,
    admitted_allocation: AdmittedAllocation | None = None,
    creation_key: str | None = None,
    reconcile_pending: bool = False,
    creation_intent: CreationIntent | None = None,
    identity_mode: IdentityMode = "legacy",
    build_launch_plan: bool = True,
    receiving_allocation: ReceivingAllocation | None = None,
    copilot_args: list[str] | None = None,
    acp_launch: bool = False,
) -> dict[str, Any]:
    """Create a new worktree and return a dict with worktree info + launch plan.

    Performs the side-effects (fetch, git worktree add, tracking YAML,
    permissions) but does NOT launch copilot.  Returns a dict suitable
    for JSON serialization.

    ``kind="system"`` marks the worktree as daemon-owned (hidden from the
    Picker, exempt from routine cleanup); ``owner``/``name`` label it for the
    System-menu browse view.

    ``no_pair`` opts THIS creation out of the paired-knowledge carve
    regardless of ``origin`` -- for a registrar/pool declaration that has no
    bound knowledge repo to give every worker (e.g. a portable pool). It is
    a narrower, per-call sibling of the blunt whole-host
    ``AGENT_WORKTREES_NO_PAIR`` env var; either one skips the carve.

    ``pending_seed`` stages an optional New first-turn intent in external
    worktree state through the daemon writer. This function never launches
    Copilot; its returned plan carries the intent identity without claiming it.

    ``creation_key`` retains one allocation across retries. Keyed results carry
    allocation metadata rather than an executable launch plan.

    Raises ``RuntimeError`` on failure.
    """
    if reconcile_pending and (not isinstance(creation_key, str) or not creation_key.strip()):
        from .creation_requests import CreationRequestFailure
        raise CreationRequestFailure("invalid", "--reconcile-pending requires a non-empty --creation-key")
    core = _core()
    from .execution_spaces import require_current_execution_space, require_record_mutation
    from .dispatch_cohort import DispatchCohort

    cohort = (
        DispatchCohort.from_attempt(dispatch_attempt)
        if dispatch_attempt is not None and "cohort" in dispatch_attempt else None
    )

    if (build_launch_plan and kind != "system") or pending_seed:
        from .launch_preflight import require_repository_hosting

        require_repository_hosting(config.default_repo.anchor)
    require_current_execution_space(config)
    validate_mode(identity_mode)
    if receiving_allocation is not None:
        if not isinstance(receiving_allocation, ReceivingAllocation):
            raise ValueError("receiving creation requires an admitted allocation")
        receiving_allocation.require_current(config)
        if (
            owner_ref != receiving_allocation.origin
            or build_launch_plan or pending_seed
            or creation_key is None and creation_intent is None
            or creation_key is not None and creation_key != receiving_allocation.key
        ):
            raise ValueError("receiving creation requires its journaled owner and sessionless operation")
    from . import sparse_checkout
    resolved_sparse = sparse_spec if sparse_spec is not None else sparse_checkout.resolve_sparse_spec(config.default_repo.anchor, sparse_paths=sparse_paths, sparse_mode=sparse_mode)
    if creation_key is not None:
        from . import creation_replay, creation_requests

        if receiving_allocation is not None:
            from .receiving_creation_recovery import original_no_pair

            no_pair = original_no_pair(config, creation_key, no_pair)
        options: ReceivingCreationOptions = {
            "profile": profile, "profile_is_explicit": profile_is_explicit,
            "no_mux": no_mux, "kind": kind, "owner": owner, "interface": interface,
            "origin": origin, "name": name, "parent_session": parent_session,
            "inherit_parent_session": inherit_parent_session,
            "caller_worktree": caller_worktree, "owner_ref": owner_ref,
            "dispatch_attempt": dispatch_attempt, "launch_preflight": launch_preflight,
            "recovery": recovery, "bound_agent": bound_agent,
            "sparse_paths": list(resolved_sparse.effective_patterns()) if resolved_sparse is not None else None,
            "sparse_mode": resolved_sparse.mode if resolved_sparse is not None else None,
            "no_pair": no_pair, "pending_seed": pending_seed,
            "defer_projections": defer_projections,
            "pending_seed_id": pending_seed_id, "allocation": allocation,
            "identity_mode": identity_mode, "admitted_allocation": admitted_allocation,
            "build_launch_plan": build_launch_plan,
        }
        if receiving_allocation is not None:
            options["receiving_allocation"] = receiving_allocation
        if copilot_args:
            options["copilot_args"] = list(copilot_args)
        seed_facts = (
            session_model_state.yaml_fields(
                session_model_state.selection_from_cli_args(copilot_args)
            )
            if copilot_args else {}
        )
        facts = creation_requests.allocation_facts(config, **options)
        if seed_facts:
            facts = {**facts, "model_selection": seed_facts}
        options["sparse_paths"] = None
        options["sparse_mode"] = None
        if reconcile_pending:
            return creation_requests.reconcile_pending(
                config, creation_key, facts,
                validate_record=lambda record: require_record_mutation(record, config),
                validate_replay=lambda record, receipt: creation_replay.require_completed_record(
                    record, config, receipt,
                ),
            )
        return creation_requests.create(
            config, creation_key, facts,
            lambda reserve: _create_worktree_core(
                config, **options, sparse_spec=resolved_sparse, creation_intent=reserve,
            ),
            validate_record=lambda record: require_record_mutation(record, config),
            validate_replay=lambda record, receipt: creation_replay.require_completed_record(
                record, config, receipt,
            ),
        )
    if admitted_allocation is not None:
        if allocation is not None or kind != "session":
            raise ValueError("Complete admitted allocation requires a session and no partial allocation")
        admitted_allocation.require_current(config)
    elif allocation is not None and identity_mode != "legacy":
        raise ValueError("tuple creation requires complete admitted allocation identity, not timestamp/suffix")
    machine_identity = (
        admitted_allocation.machine_identity if admitted_allocation is not None
        else new_machine_identity(config, identity_mode)
    )
    # Stage D: local-shadow deferred names via _self_override (keeps create/worktree_ops_cli cluster-free).
    from . import claims_cli as _claims_cli
    from . import resolve_launch_cli as _resolve_launch_cli
    from . import worktree_ops_cli as _worktree_ops_cli

    _coordination_readiness_for_owner_ref = _self_override(vars(core), "_coordination_readiness_for_owner_ref", _claims_cli._coordination_readiness_for_owner_ref)
    CoordinationReadinessFailure = _self_override(vars(core), "CoordinationReadinessFailure", _claims_cli.CoordinationReadinessFailure)
    _resolve_owner_ref_record_path = _self_override(vars(core), "_resolve_owner_ref_record_path", _claims_cli._resolve_owner_ref_record_path)
    _validate_profile_assignment_config = _self_override(vars(core), "_validate_profile_assignment_config", _resolve_launch_cli._validate_profile_assignment_config)
    _apply_assignment_env = _self_override(vars(core), "_apply_assignment_env", _resolve_launch_cli._apply_assignment_env)
    _launch_profile_selection = _self_override(vars(core), "_launch_profile_selection", _resolve_launch_cli._launch_profile_selection)
    _reflect_assignment = _self_override(vars(core), "_reflect_assignment", _resolve_launch_cli._reflect_assignment)
    _slugify = _self_override(vars(core), "_slugify", _worktree_ops_cli._slugify)

    repo = config.default_repo
    if kind != "system" and getattr(repo, "knowledge_only", False):
        raise RuntimeError(
            f"'{config.repo_name}' is a knowledge-only companion repo "
            "(knowledge_only: true) -- it cannot be driven directly. "
            "It is carved automatically as a paired '-k' worktree when the "
            "stateless harness bound to it (see its knowledge_repo config) "
            "creates its own worktree; work there instead."
        )
    plat = cast(ConfigPlatform, cfg).detect_platform()

    if admitted_allocation is not None:
        timestamp, suffix = admitted_allocation.timestamp, admitted_allocation.suffix
    elif allocation is None:
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        suffix = secrets.token_hex(2)
    else:
        timestamp, suffix = allocation
    worktree_id, branch, worktree_path = creation_parameters(
        config, kind=kind, machine_identity=machine_identity, timestamp=timestamp, suffix=suffix,
        partial=allocation is not None,
        system_slug=_slugify(name or owner or "daemon") if kind == "system" else "",
        admitted=admitted_allocation,
    )
    if owner_ref and receiving_allocation is None:
        parsed_owner = cast(TrackingCreation, tracking).parse_claim_ref(owner_ref)
        if parsed_owner is None or not parsed_owner.is_qualified:
            raise RuntimeError(
                f"--owner-ref must be qualified as machine/project/worktree_id (got {owner_ref!r})"
            )
        assert parsed_owner.machine is not None
        from .execution_spaces import require_owner_identity
        from .legacy_wsl_record_locality import resolve_legacy_wsl_owner_ref

        if (
            (machine_identity is not None or resolve_legacy_wsl_owner_ref(parsed_owner, config) is None)
            and not require_owner_identity(parsed_owner.machine, config)
        ):
            raise RuntimeError(
                f"cross-space owner {owner_ref} cannot synchronously accept "
                "this worktree obligation; use a dispatch/lease flow that "
                "persists remote ownership before creation"
            )
        readiness = _coordination_readiness_for_owner_ref(owner_ref, config)
        if not readiness.ready:
            raise CoordinationReadinessFailure(readiness)

    _validate_profile_assignment_config(config)
    launches_copilot = build_launch_plan and kind != "system" and creation_intent is None
    fake_args = None
    if launches_copilot or pending_seed:
        fake_args = argparse.Namespace(
            copilot_args=list(copilot_args or []),
            recovery=recovery,
            no_mux=no_mux,
            no_resume=False,
            bridge=(kind == "bridge" or interface == "acp"),
            json=acp_launch,
            profile=(profile.name if profile is not None and profile_is_explicit else None),
        )
        launch_preflight = launch_preflight or core._preflight_launch(
            config,
            fake_args,
            worktree_path,
            allocation_source=repo.anchor,
        )
        assert launch_preflight is not None
        if launch_preflight.error:
            raise core.LaunchPreflightError(launch_preflight.error)

    # Round-6 review finding: preflight the PAIRED-KNOWLEDGE allocation policy here, BEFORE
    # any side effect below (owner claim, harness git worktree/branch, tracking record) --
    # the ONLY preflight this policy previously had lived inside `_carve_paired_knowledge`,
    # which `_create_worktree_core` calls AFTER the harness worktree/branch/record already
    # exist, so a violation there still left those harness side effects behind (and without
    # the orphan-path context the later revalidation adds). This mirrors the harness's own
    # preflight-then-revalidate-under-lock shape immediately below;
    # `_carve_paired_knowledge`'s own preflight/revalidation stay in place as defense in
    # depth for the narrower TOCTOU window between here and its own carve.
    #
    # Pairing applies to every agent-hosting kind (`session` and `bridge`,
    # excluding daemon-owned `system`) regardless of `origin`: reciprocal
    # disposal releases both halves together, while `no_pair` is the explicit
    # per-call opt-out for a registrar/pool with no bound knowledge repo.
    from .paired_allocation_location import PAIRABLE_KINDS
    if kind in PAIRABLE_KINDS and not no_pair:
        with step("Validating paired worktree policy", worktree_id=worktree_id):
            core._paired_knowledge_allocation_preflight(config)

    Path(repo.worktree_root).mkdir(parents=True, exist_ok=True)

    with step("Preparing worktree source", worktree_id=worktree_id):
        prepared = core._prepare_worktree_source(
            repo.anchor,
            remote=repo.remote,
            default_branch=repo.default_branch,
            fast_forward_anchor=config.auto_fast_forward,
            label="repository",
        )

    # pr-attribution-codenames Phase 2 (#2838): assign the codename FIRST --
    # before the owner claim is journaled and before the git worktree/branch
    # is created. An allocation failure (an exhausted finite configured
    # wordlist) must never leave the owner ledger with a live obligation
    # pointing at a worktree that was never created, nor an orphaned
    # checkout with no tracking record. The whole sequence below (allocate
    # -> acquire the owner record lock -> journal owner claim -> create the
    # git worktree -> write the record) is held under one cross-process
    # allocation lock so two concurrent `create` calls can never observe the
    # same existing codename set and choose the same candidate.
    #
    # Lock order is always this module's `allocation_lock` (outer) then any
    # per-record lock (inner) -- here, the owner's -- never the reverse.
    # `codename_tracking.ensure_codename` (the resume/status backfill path)
    # acquires them in this same order; reversing it here (owner lock, then
    # allocation lock, as an earlier revision did) is a real cross-process
    # deadlock hazard against a concurrent backfill of that same owner
    # worktree's own codename.
    #
    # codename-attribution-by-default (round-21 finding): preflight the
    # allocation-time policy BEFORE any create side effect below (owner
    # claim journal, git worktree/branch, tracking record) -- a distinct,
    # more severe gap than the paired-knowledge path since this is the
    # ordinary `create` path every worktree goes through.
    new_codename_source = codename_tracking.classify_codename_source(
        getattr(repo, "codename", None)
    )
    codename_tracking.check_allocation_policy(
        pr_enabled=bool(getattr(repo.pr, "enabled", False)),
        codename_source=new_codename_source,
        source_attribution_configured=bool(
            getattr(repo.pr, "source_attribution_configured", False)
        ),
    )
    tracking_path = (
        cfg.tracking_dir(config.repo_name) if creation_intent is not None else cfg.tracking_dir()
    )
    tracking_path.mkdir(parents=True, exist_ok=True)
    with step("Allocating worktree identity", worktree_id=worktree_id, creation_advisory=True), codename_tracking.allocation_lock(
        tracking_path,
    ):
        # Second revalidation (round-13/14 finding, sharpened by a PR
        # #3037 review finding) immediately before the first side effect
        # below -- RECOMPUTES from a freshly-loaded config, never reuses
        # the pre-lock `repo`/`new_codename_source` snapshot above: a
        # config change landing in the window between the preflight and
        # this point must be observed here, or re-checking the SAME
        # stale values (which can never disagree with themselves) makes
        # the claimed TOCTOU-window shrink hollow.
        try:
            fresh_config = cfg.load_config(project=config.repo_name)
            fresh_repo = fresh_config.default_repo
            fresh_codename_source = codename_tracking.classify_codename_source(
                getattr(fresh_repo, "codename", None)
            )
            fresh_pr_enabled = bool(getattr(fresh_repo.pr, "enabled", False))
            fresh_sac = bool(
                getattr(fresh_repo.pr, "source_attribution_configured", False)
            )
            fresh_wordlist_config = fresh_config
        except Exception:
            # PR #3037 review finding: never fall back to the pre-lock
            # snapshot on a reload failure -- degrade to the
            # conservative, ALWAYS-non-authorizing state instead (see the
            # matching fix in _carve_paired_knowledge for the full
            # rationale).
            fresh_codename_source = "custom"
            fresh_pr_enabled = True
            fresh_sac = False
            fresh_wordlist_config = config
        codename_tracking.check_allocation_policy(
            pr_enabled=fresh_pr_enabled,
            codename_source=fresh_codename_source,
            source_attribution_configured=fresh_sac,
        )
        if admitted_allocation is not None:
            admitted_allocation.require_current(fresh_config)
        elif machine_identity is not None:
            require_same_machine_identity(fresh_config, machine_identity)
        new_codename = session_id_allocation.codename_for(
            worktree_id, tracking_path, codename_tracking.wordlist_for_repo(fresh_wordlist_config)
        )

        # Creator ownership is established before the resource exists, and
        # its ledger lock stays held until the child tracking record is
        # durable. Thus finalize cannot hand off/clean a not-yet-created
        # child reference.
        owner_guard = None
        if owner_ref and receiving_allocation is None:
            owner_path, _owner_id, owner_err = _resolve_owner_ref_record_path(owner_ref, config)
            if owner_err or owner_path is None or not owner_path.exists():
                raise RuntimeError(owner_err or f"owner ledger is missing: {owner_ref}")
            owner_guard = tracking._RecordLock(owner_path, require_sidecar=True)
            owner_guard.__enter__()

        try:
            receiving_nonce = secrets.token_hex(8)
            from .paired_allocation_location import reserve as reserve_pair_location
            reserve_pair_location(
                config, worktree_id, receiving_nonce, kind=kind, no_pair=no_pair,
                machine_identity=machine_identity, platform_name=plat,
            )
            if receiving_allocation is not None:
                receiving_allocation.require_planned_identity(
                    worktree_id, receiving_nonce, str(worktree_path), branch,
                )
            if creation_intent is not None:
                receiving_recovery = {}
                if receiving_allocation is not None:
                    from . import creation_replay, receiving_creation_recovery

                    receiving_recovery = {"receiving_recovery": {
                        "timestamp": timestamp, "suffix": suffix,
                        "execution_origin": creation_replay.execution_origin(config),
                        "pairing": (
                            receiving_creation_recovery.pairing_facts(config)
                            if kind in PAIRABLE_KINDS and not no_pair else None
                        ),
                    }}
                creation_intent({
                    "id": worktree_id, "path": worktree_path,
                    "branch": branch, "repo": config.repo_name,
                    **({"creation_nonce": receiving_nonce} if receiving_nonce is not None else {}),
                    **receiving_recovery,
                })
            if owner_guard is not None and not core._journal_owner_reciprocal_claim(
                config, worktree_id, owner_ref, owner_locked=True,
                **({"machine_identity": machine_identity} if machine_identity is not None else {}),
            ):
                raise RuntimeError(f"owner {owner_ref} cannot accept a new worktree obligation")

            creation_diagnostics.emit(
                "branch_notice", lambda: print(f"Creating worktree on branch {branch}...", file=sys.stderr),
                worktree_id=worktree_id,
            )
            with step("Creating Git worktree", worktree_id=worktree_id, creation_advisory=True):
                git_ops.create_worktree(
                    repo.anchor, worktree_path, branch, prepared.start_point,
                    **({"sparse": resolved_sparse} if resolved_sparse is not None else {}),
                )

            record_options: CreationRecordOptions = {}
            if machine_identity is not None:
                record_options["machine_identity"] = machine_identity
            if receiving_allocation is not None:
                record_options["receiving_allocation"] = receiving_allocation
            record = cast(TrackingCreation, tracking).create_new_record(
                worktree_id=worktree_id, branch=branch, worktree_path=worktree_path,
                repo=config.repo_name,
                machine=machine_identity.machine if machine_identity is not None else config.machine,
                platform_name=plat, tracking_path=tracking_path,
                kind=kind, owner=owner, interface=interface, origin=origin,
                codename=new_codename, codename_source=fresh_codename_source,
                dispatch_attempt=(
                    tracking.DispatchAttempt(
                        task_id=str(dispatch_attempt["task_id"]),
                        reservation_key=str(dispatch_attempt["reservation_key"]),
                        attempt=int(cast("str | int", dispatch_attempt["attempt"])),
                        driver=str(dispatch_attempt["driver"]),
                        supervisor=str(dispatch_attempt["supervisor"]),
                        creator_machine=machine_identity.execution_machine if machine_identity is not None else config.machine,
                        cohort=cohort,
                    )
                    if dispatch_attempt is not None else None
                ),
                # #1029 / #2178 / resource-claims: parent session, caller, and owner links.
                parent_session=core._creation_parent_session(parent_session, inherit_ambient=inherit_parent_session),
                caller_worktree=caller_worktree or None, owner_ref=owner_ref or None,
                bound_agent=bound_agent or None, **sparse_checkout.record_kwargs(resolved_sparse),
                model_selection=session_model_state.selection_from_cli_args(copilot_args) if copilot_args else None,
                pending_seed=None, creation_nonce=receiving_nonce, **record_options,
            )
        finally:
            if owner_guard is not None:
                owner_guard.__exit__(None, None, None)

    from . import launch_seed_state
    from .launch_seed_exec import deferred_command

    seed_id = pending_seed_id or uuid.uuid4().hex
    try:
        if launches_copilot or pending_seed:
            from . import agent_policy

            agent_policy.require(worktree_path)
        staged_seed = None
        if pending_seed:
            with step("Staging launch prompt", worktree_id=worktree_id):
                staged_seed = launch_seed_state.stage(
                    record.yaml_path, kind="new", text=pending_seed, seed_id=seed_id,
                )
        if build_launch_plan and permissions.clone_permissions(repo.anchor, worktree_path):
            print("Copied Copilot permissions to worktree path.", file=sys.stderr)
        activity.log_event("worktree_created", worktree_id=worktree_id, branch=branch)
        if build_launch_plan and permissions.ensure_trusted_folder(worktree_path):
            print("Added worktree path to trustedFolders.", file=sys.stderr)
        if build_launch_plan and permissions.ensure_extension_permission_approvals(worktree_path):
            print("Pre-approved facility extension permissions for worktree path.", file=sys.stderr)
        if build_launch_plan:
            local_cache_refresh.prepare_checkout_overlay(worktree_path, ensure_trust=True, lock_timeout=30.0)
        checked_profile = getattr(launch_preflight, "checked_profile", None)
        tool_options = {"checked_profile": checked_profile} if checked_profile is not None else {}
        local_cache_refresh.prepare_tool_roster(worktree_path, config=config, **tool_options)
        composition_ready = _complete_created_pair(
            config, record, timestamp=timestamp, suffix=suffix, no_pair=no_pair,
        )
        if build_launch_plan and not defer_projections and composition_ready:
            local_cache_refresh.prepare_admitted_launch(
                worktree_path, **({"config": config, **tool_options} if tool_options else {}),
            )
        if launches_copilot:
            application_admission.require_received_applications(config, worktree_path, launch_preflight)
        wt_out = core._worktree_to_dict(record)
        result = {"worktree": job_orchestration_cli.with_emergent_worktree(wt_out)}
        if receiving_allocation is not None:
            from .receiving_creation_recovery import note_ready

            note_ready(record, config)
        if not launches_copilot:
            return result
        assert fake_args is not None
        assert launch_preflight is not None
        selection = _launch_profile_selection(
            config, fake_args, record, lane="new", generation_key=f"new:{worktree_id}",
            ordinary_profile=profile, explicit_profile=profile if profile_is_explicit else None,
        )
        _reflect_assignment(record, selection)
        launch_cmd = core._build_launch_cmd(
            config, fake_args, worktree_path, profile=selection.profile,
            preflight=launch_preflight,
        )
        env = _apply_assignment_env(
            core._build_env(
                selection.profile, core._repo_session_env(config, worktree_path),
                work_dir=worktree_path,
                config=config,
            ), selection,
        )
        env["WORKTREE_NO_PROVISION"] = "0"
        launch_cmd = deferred_command(
            launch_cmd, record.yaml_path,
            seed_id=staged_seed.seed_id if staged_seed is not None else None,
            admission_only=staged_seed is None, environment=env, mux=not no_mux,
        )
        result["worktree"] = core._worktree_to_dict(record)
        result["launch"] = {
            "action": "exec", "work_dir": worktree_path, "cmd": launch_cmd, "env": env,
            "worktree_id": worktree_id, "post_exit": True, "no_mux": no_mux,
            "record_path": str(record.yaml_path),
            "pane_shell_version": 1,
            "seed_claimed": False, "seed_pending": staged_seed is not None,
            "seed_id": staged_seed.seed_id if staged_seed else None,
            "seed_kind": staged_seed.kind if staged_seed else None,
            "project": config.repo_name,
        }
        if selection.assignment is not None:
            result["launch"]["profile_assignment"] = profile_assignment.metadata(selection.assignment)
        return result
    except OwnedCleanupError as exc:
        cleanup_context = cast(CreationCleanupContext, exc)
        cleanup_context.worktree = {
            "id": record.worktree_id, "path": record.worktree_path,
            "branch": record.branch, "repo": record.repo,
        }
        cleanup_context.seed_id = seed_id
        if add_note := getattr(exc, "add_note", None):
            add_note(f"Worktree {record.worktree_id} was allocated at {record.worktree_path}; "
                     "cleanup remains unconfirmed. Retain cleanup custody; do not retry New.")
        raise
    except LaunchSeedStagingFailure:
        raise
    except Exception as exc:
        # The record already exists. Re-raise every tail failure with its
        # identity and original cause; never disguise it as a failed create.
        raise LaunchSeedStagingFailure(record, seed_id, exc) from exc
