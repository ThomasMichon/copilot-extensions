"""Explicit, revision-bound local reconciliation for stale publishing PR attempts.

Preserves original reservation evidence and records an honest unknown transport
outcome; never fabricates a merge, closes a provider PR, or alters Git state.
"""

from __future__ import annotations

import getpass
import os
import subprocess
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from agent_procutil.owned_process import OwnedCleanupError
import yaml

from . import config as cfg, finalize_landing, finalize_ref, git_acquisition_budget, git_ops
from . import pr_authority, pr_creation_state as state, pr_publication_state
from . import pr_publish, providers, tracking
from .git_repository_environment import repository_identity_scope

CONTRACT = "agent-worktrees.pr-creation-reconciliation.v1"
SUPPORTED_OUTCOMES: tuple[str, ...] = ("unknown", "pushed-only", "absent-head")
_RECONCILE_BUDGET_SECONDS = 60.0
_RECOVERY_KEYS = frozenset({
    "recovery_contract",
    "recovery_outcome",
    "recovery_reason",
    "recovery_actor",
    "recovery_at",
    "recovery_revision",
    "recovery_head",
    "recovery_upstream",
})

_RECONCILE_WARNING = (
    "pr-reconcile-creation locally retires one stale creating/publishing reservation "
    "whose provider outcome is unknown -- it does NOT close a provider PR, fabricate a "
    "merge, reset Git, or release unrelated claims.\n"
    "Verify that no matching PR exists on the provider and that the worktree's source "
    "has already landed, then after explicit operator approval re-run with "
    "--expected-revision <revision> from pr-status --all --no-live --json and --confirm."
)


def _is_hex_sha(value: str) -> bool:
    return len(value) in (40, 64) and all(c in "0123456789abcdef" for c in value)


def _git(cwd: str, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return git_ops.git(
        "--no-optional-locks", "--no-replace-objects", "-c", "core.fsmonitor=false",
        *args, cwd=cwd, check=check, isolated_repository=True,
        timeout=30, kill_tree=True,
    )


def _legacy_publishing(
    pr: tracking.PRRecord, record: tracking.WorktreeRecord | None = None,
) -> bool:
    return bool(
        set(pr.creation) == state._RESERVATION_KEYS
        and state._bound(pr)
        and pr.creation["phase"] == "publishing"
        and pr_publication_state.unpublished(pr)
        and (record is None or pr.creation["owner"] == state.owner(record))
    )


def _pushed_only_expected_sha(pr: tracking.PRRecord) -> str:
    return (pr.head_sha or pr.creation.get("push_head", "")).strip().lower()


def _pushed_only_publishing(
    pr: tracking.PRRecord, record: tracking.WorktreeRecord | None = None,
) -> bool:
    """Recognize an unnumbered publishing attempt with intact first-push proof.

    Covers both live (``creating``/``open``) and locally closed/cancelled
    (``closed``/``cancelled``) unnumbered ``phase=publishing`` records; live
    remote-head observation later distinguishes ``pushed-only`` (remote tip
    matches ``push_head``) from ``absent-head`` (remote tip positively absent).
    """
    keys = set(pr.creation)
    if keys not in (
        state._RESERVATION_KEYS | state._PUBLICATION_KEYS,
        state._RESERVATION_KEYS | state._PUBLICATION_KEYS | {"push_backup"},
    ):
        return False
    if not (
        state._bound(pr)
        and pr.creation.get("phase") == "publishing"
        and (record is None or pr.creation["owner"] == state.owner(record))
        and pr.creation.get("push_binding") == state._publication_binding(pr)
        and _is_hex_sha(pr.creation.get("push_head", "").strip().lower())
    ):
        return False
    push_source = pr.creation.get("push_source", "")
    if not push_source or (record is not None and push_source not in (record.branch, pr.branch)):
        return False
    if (
        pr.number is not None
        or pr.url
        or pr.head_observed_at
        or pr.head_observed_api_base
        or pr.attribution_head
        or pr.state not in ("creating", "open", "closed", "cancelled")
    ):
        return False
    if pr.state in ("creating", "open") and pr.closed_at:
        return False
    if pr.state == "creating":
        return pr_publication_state.unpublished(pr)
    if pr.state == "open" and not _is_hex_sha(pr.head_sha.strip().lower()):
        return False
    if pr.head_sha and not _is_hex_sha(pr.head_sha.strip().lower()):
        return False
    if pr.remote and pr.remote != pr.creation["remote"]:
        return False
    if pr.head_identity and pr.head_identity != pr.creation["identity"]:
        return False
    if pr.rewrite_identity and pr.rewrite_identity != pr.creation["identity"]:
        return False
    if pr.rewrite_owner and record is not None and pr.rewrite_owner != f"{record.worktree_id}:{pr.branch}":
        return False
    if pr.head_repo and pr.head_repo.casefold() != pr.repo.casefold():
        return False
    return True


def _reconcile_outcome(
    pr: tracking.PRRecord, record: tracking.WorktreeRecord | None = None,
) -> str | None:
    if _legacy_publishing(pr, record):
        return "unknown"
    if _pushed_only_publishing(pr, record):
        return "absent-head" if pr.state in ("closed", "cancelled") else "pushed-only"
    return None


def retired(pr: tracking.PRRecord) -> bool:
    """Recognize only a complete local retirement receipt, never a provider merge."""
    if not getattr(pr, "creation", None):
        return False
    keys = set(pr.creation)
    outcome = pr.creation.get("recovery_outcome")
    legacy_shape = (
        outcome == "unknown"
        and keys == state._RESERVATION_KEYS | _RECOVERY_KEYS
        and pr_publication_state.unpublished(replace(pr, state="creating", closed_at=""))
    )
    pushed_only_shape = (
        outcome in ("pushed-only", "absent-head")
        and keys in (
            state._RESERVATION_KEYS | state._PUBLICATION_KEYS | _RECOVERY_KEYS,
            state._RESERVATION_KEYS | state._PUBLICATION_KEYS | {"push_backup"} | _RECOVERY_KEYS,
        )
        and pr.creation.get("push_binding") == state._publication_binding(pr)
        and _is_hex_sha(pr.creation.get("push_head", "").strip().lower())
        and pr.number is None
        and not pr.url
        and not pr.head_observed_at
        and not pr.head_observed_api_base
        and not pr.attribution_head
    )
    if not (
        (legacy_shape or pushed_only_shape)
        and state._bound(pr)
        and pr.creation.get("phase") == "publishing"
        and pr.creation.get("recovery_contract") == CONTRACT
        and pr.state == "abandoned"
        and pr.closed_at == pr.creation["recovery_at"]
        and all(pr.creation[k].strip() for k in _RECOVERY_KEYS)
    ):
        return False
    if not _is_hex_sha(pr.creation["recovery_head"]):
        return False
    revision = pr.creation["recovery_revision"]
    return revision.isascii() and revision.isdecimal() and int(revision) < pr.pr_revision


def retired_pushed_only_landed(pr: tracking.PRRecord, upstream: str, cwd: str) -> bool:
    """True iff *pr* is a retired pushed-only/absent-head attempt whose pushed head(s) landed and branch has no extra unmerged commits."""
    if not retired(pr):
        return False
    outcome = pr.creation.get("recovery_outcome")
    if outcome not in ("pushed-only", "absent-head"):
        return False
    pushed_sha = _pushed_only_expected_sha(pr)
    if not _is_hex_sha(pushed_sha):
        return False
    if outcome == "absent-head":
        expected_shas = sorted({
            sha
            for sha in (pushed_sha, pr.creation.get("push_head", "").strip().lower())
            if _is_hex_sha(sha)
        })
    else:
        expected_shas = [pushed_sha]
    for sha in expected_shas:
        verdict = finalize_ref.landing(sha, upstream, cwd)
        if verdict.ancestor is None or not verdict.landed:
            return False
    extra = git_ops.git(
        "rev-list", "--count", "--end-of-options", pr.branch,
        *(f"^{sha}" for sha in expected_shas), f"^{upstream}", "--",
        cwd=cwd, check=False,
    )
    count = extra.stdout.strip()
    return extra.returncode == 0 and count == "0"


def _result(base: dict[str, Any], pr: tracking.PRRecord, *, already: bool) -> dict[str, Any]:
    outcome = pr.creation.get("recovery_outcome", "unknown")
    payload: dict[str, Any] = {
        **base,
        "success": True,
        "state": pr.state,
        "pr_id": pr.pr_id,
        "pr_revision": pr.pr_revision,
        "creation_reconciled": True,
        "already_reconciled": already,
        "publication_outcome": outcome,
        "provider_closed": False,
        "claim_released": False,
    }
    if outcome == "pushed-only":
        payload["remote_branch_preserved"] = True
    elif outcome == "absent-head":
        payload["remote_branch_absent"] = True
    return payload


def _clean_head(cwd: str) -> str:
    if not cwd or not Path(cwd).is_dir():
        raise ValueError("Owning worktree checkout is absent; verify source before reconciling.")
    status = _git(
        cwd, "status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none",
        check=False,
    )
    if status.returncode != 0:
        raise ValueError("Cannot verify clean worktree status; reconciliation refused.")
    if status.stdout.strip():
        raise ValueError("Worktree has uncommitted or untracked changes; reconciliation refused.")
    head = _git(cwd, "rev-parse", "--verify", "HEAD", check=False)
    sha = str(head.stdout).strip().lower()
    if head.returncode != 0 or not _is_hex_sha(sha):
        raise ValueError("Cannot read worktree HEAD commit; reconciliation refused.")
    return sha


def _live_upstream_commit(remote: str, upstream_ref: str, cwd: str) -> tuple[str | None, bool]:
    """Return ``(verified_live_sha, stale)`` for a remote-tracking upstream ref."""
    prefix = f"refs/remotes/{remote}/"
    if not upstream_ref.startswith(prefix):
        return None, False
    branch = upstream_ref[len(prefix):]
    if not branch:
        return None, False
    live_tip = pr_publish._tip(remote, branch, cwd)
    if not live_tip or not _is_hex_sha(live_tip.lower()):
        return None, False
    live_sha = live_tip.lower()
    local = _git(cwd, "rev-parse", "--verify", f"{upstream_ref}^{{commit}}", check=False)
    if local.returncode != 0 or str(local.stdout).strip().lower() != live_sha:
        return None, True
    return live_sha, False


def _remaining_deadline(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("creation reconciliation exceeded its shared deadline")
    return remaining


@repository_identity_scope()
def _verify_clean_and_landed(
    record: tracking.WorktreeRecord,
    config: cfg.Config,
    *,
    deadline: float | None = None,
    extra_commits: tuple[str, ...] = (),
) -> tuple[str, str]:
    cwd = record.worktree_path
    effective_deadline = deadline if deadline is not None else time.monotonic() + _RECONCILE_BUDGET_SECONDS
    with git_acquisition_budget.acquisition_budget(effective_deadline, no_replace_objects=True):
        head_sha = _clean_head(cwd)
        checked_extra: list[str] = []
        for sha in extra_commits:
            norm = sha.strip().lower()
            if not norm or norm == head_sha or norm in checked_extra:
                continue
            resolved = _git(cwd, "rev-parse", "--verify", f"{norm}^{{commit}}", check=False)
            if resolved.returncode != 0 or str(resolved.stdout).strip().lower() != norm:
                raise ValueError(
                    "Recorded pushed commit is unavailable in the local repository; "
                    "verify its history before reconciling."
                )
            checked_extra.append(norm)
        repo = config.default_repo
        candidates = [finalize_landing.remote_ref(repo, repo.default_branch)]
        pr_base = finalize_landing.pr_base(record, repo)
        if pr_base and pr_base not in candidates:
            candidates.append(pr_base)
        checked = False
        saw_stale = False
        for upstream in candidates:
            if not upstream:
                continue
            live_sha, stale = _live_upstream_commit(repo.remote, upstream, cwd)
            if stale:
                saw_stale = True
                continue
            if not live_sha:
                continue
            checked = True
            verdict = finalize_ref.landing(head_sha, live_sha, cwd)
            if verdict.ancestor is None or not verdict.landed:
                continue
            extra_ok = True
            for extra_sha in checked_extra:
                extra_verdict = finalize_ref.landing(extra_sha, live_sha, cwd)
                if extra_verdict.ancestor is None or not extra_verdict.landed:
                    extra_ok = False
                    break
            if extra_ok:
                return head_sha, upstream
    if saw_stale and not checked:
        raise ValueError(
            "Upstream tracking ref is stale relative to the live remote head; "
            "fetch upstream before reconciling."
        )
    if not checked:
        raise ValueError("Cannot verify live upstream default branch head; reconciliation refused.")
    if extra_commits:
        raise ValueError(
            "Worktree source or pushed commit is not yet landed on upstream; "
            "land or sync all relevant work before reconciling."
        )
    raise ValueError(
        "Worktree source is not yet landed on upstream; land or sync source before reconciling."
    )


def _sibling_matches_endpoint(other: tracking.PRRecord, provider: Any, endpoint: str) -> bool:
    """Confirm a sibling PR's recorded URL/creation metadata names the exact reservation host."""
    url = (other.url or "").strip()
    if not url or "://" not in url:
        return False
    if provider.authority_endpoint(url) != endpoint:
        return False
    recorded_api = (other.creation.get("api_base", "") if isinstance(other.creation, dict) else "").strip()
    if recorded_api and recorded_api != endpoint:
        return False
    return True


def _known_terminal_siblings(
    record: tracking.WorktreeRecord, pr: tracking.PRRecord, *, provider: Any, endpoint: str,
) -> dict[int, str]:
    """Return ``{pr_number: terminal_state}`` for sibling PRs on this same worktree/head/host."""
    known: dict[int, str] = {}
    for other in record.prs:
        if other.pr_id == pr.pr_id:
            continue
        if (
            other.provider == pr.provider
            and other.repo.casefold() == pr.repo.casefold()
            and other.branch == pr.branch
            and type(other.number) is int
            and other.number > 0
            and other.state in ("merged", "closed")
            and _sibling_matches_endpoint(other, provider, endpoint)
        ):
            if other.number in known and known[other.number] != other.state:
                raise ValueError(
                    f"Conflicting tracked states for sibling PR #{other.number}; reconciliation refused."
                )
            known[other.number] = other.state
    return known


def _verify_remote_and_provider(
    record: tracking.WorktreeRecord,
    pr: tracking.PRRecord,
    config: cfg.Config,
    *,
    deadline: float,
    pushed_only: bool = False,
) -> str:
    from .git_push_transport import pinned_destination

    prcfg = config.default_repo.pr
    if pr.provider != prcfg.provider:
        raise ValueError("Creation provider changed; reconciliation is not qualified.")
    provider = providers.get_provider(pr.provider)
    endpoint = provider.authority_endpoint(prcfg.api_base)
    if endpoint != pr.creation["api_base"]:
        raise ValueError("Creation provider endpoint changed; reconciliation is not qualified.")
    if pr.creation["identity"].lower() != f"{endpoint}/{pr.repo}".lower():
        raise ValueError("Creation destination is not the provider's own repository; reconciliation is unsupported.")
    known_terminal = _known_terminal_siblings(record, pr, provider=provider, endpoint=endpoint)
    confirm_absence = getattr(provider, "confirm_no_pull_by_head_v1", None)
    if not callable(confirm_absence):
        raise ValueError("Provider cannot authoritatively confirm PR-head absence for this reconciliation contract.")
    remote = pr.creation["remote"]
    cwd = record.worktree_path
    with pr_publish.publish_lock(cwd, acquire_timeout=_remaining_deadline(deadline)):
        fetch, urls, destination = pr_publish._remote_snapshot(remote, cwd=cwd)
        if destination.head_identity != pr.creation["identity"]:
            raise ValueError("Creation remote destination changed or is unreadable; reconciliation refused.")
        if destination.head_repo and destination.head_repo.casefold() != pr.repo.casefold():
            raise ValueError("Creation remote repository changed; reconciliation refused.")
        destinations = tuple(urls.stdout.splitlines())
        settings = pr_publish._transport_settings(remote, cwd=cwd)
    local = _git(cwd, "show-ref", "--verify", "--quiet", f"refs/heads/{pr.branch}", check=False)
    resolved_outcome = "unknown"
    if pushed_only:
        is_closed_or_cancelled = pr.state in ("closed", "cancelled")
        expected_sha = _pushed_only_expected_sha(pr)
        allowed_local_shas = {
            sha for sha in (expected_sha, pr.creation.get("push_head", "").strip().lower())
            if _is_hex_sha(sha)
        }
        if local.returncode == 0:
            local_tip = _git(cwd, "rev-parse", "--verify", f"refs/heads/{pr.branch}^{{commit}}", check=False)
            local_sha = str(local_tip.stdout).strip().lower()
            valid_local = (
                local_sha in allowed_local_shas if is_closed_or_cancelled else local_sha == expected_sha
            )
            if local_tip.returncode != 0 or not valid_local:
                raise ValueError(
                    "Local PR branch differs from the recorded pushed commit; reconciliation refused."
                )
        elif local.returncode != 1:
            raise ValueError("Cannot inspect local PR branch state; reconciliation refused.")
        with pinned_destination(remote, destinations, settings, fetch_url=fetch.stdout.rstrip("\r\n")):
            tip = pr_publish._tip(remote, pr.branch, cwd)
        if tip is None:
            raise ValueError("Cannot confirm remote PR head; reconciliation refused.")
        if is_closed_or_cancelled:
            if tip:
                raise ValueError(
                    "Remote PR head still exists for a closed or cancelled publishing record; "
                    "inspect or reconcile it instead of retiring locally."
                )
            resolved_outcome = "absent-head"
        else:
            if not tip:
                raise ValueError(
                    "Remote PR head is absent; pushed-only reconciliation requires the exact "
                    "recorded remote branch and commit."
                )
            if tip.lower() != expected_sha:
                raise ValueError(
                    "Remote PR head differs from the recorded pushed commit; "
                    "inspect or reconcile it instead of retiring locally."
                )
            resolved_outcome = "pushed-only"
    else:
        if local.returncode != 1:
            raise ValueError("Local PR-head absence is not confirmed; reconciliation refused.")
        with pinned_destination(remote, destinations, settings, fetch_url=fetch.stdout.rstrip("\r\n")):
            tip = pr_publish._tip(remote, pr.branch, cwd)
        if tip is None:
            raise ValueError("Cannot confirm remote head absence; reconciliation refused.")
        if tip:
            raise ValueError("The remote PR head still exists; inspect or reconcile it instead of retiring locally.")
    token = providers.account_token_for_slug(pr.repo, prcfg)
    find_pull = getattr(provider, "find_pull_by_head", None)
    if callable(find_pull):
        found = find_pull(pr.repo, pr.branch, api_base=prcfg.api_base, token=token)
        if found is not None and getattr(found, "number", None) is not None:
            found_num = getattr(found, "number")
            observed_state = (
                "merged" if getattr(found, "merged", False)
                else str(getattr(found, "state", "") or "").strip().lower()
            )
            if found_num not in known_terminal or observed_state != known_terminal[found_num]:
                found_state = observed_state or "unknown"
                raise ValueError(
                    f"Provider already has PR #{found_num} ({found_state}) for head '{pr.branch}'; "
                    "reconcile the tracked PR instead of retiring locally."
                )
    if known_terminal:
        try:
            absence_ok = confirm_absence(
                pr.repo, pr.branch, api_base=prcfg.api_base, token=token,
                known_terminal=known_terminal,
            )
        except TypeError:
            raise ValueError(
                "Provider cannot authoritatively verify known terminal sibling PRs on this head."
            ) from None
    else:
        absence_ok = confirm_absence(pr.repo, pr.branch, api_base=prcfg.api_base, token=token)
    if absence_ok is not True:
        raise ValueError("Provider PR-head absence is not confirmed; reconciliation refused.")
    return resolved_outcome


def _settle(
    base: dict[str, Any],
    path: Path,
    record: tracking.WorktreeRecord,
    pr: tracking.PRRecord,
    expected_revision: int,
    reason: str,
    head_sha: str,
    upstream_ref: str,
    *,
    outcome: str,
    deadline: float,
) -> dict[str, Any]:
    with tracking._RecordLock(path, timeout=min(2.0, _remaining_deadline(deadline)), require_sidecar=True):
        fresh = tracking.load_record(path)
        matches = [p for p in fresh.prs if p.pr_id == pr.pr_id]
        current = matches[0] if len(matches) == 1 else None
        current_outcome = _reconcile_outcome(current, fresh) if current is not None else None
        outcome_valid = (
            current_outcome == "unknown"
            if outcome == "unknown"
            else (
                current_outcome in ("pushed-only", "absent-head")
                and not (outcome == "pushed-only" and current is not None and current.state in ("closed", "cancelled"))
            )
        )
        authority_unchanged = (
            current is not None
            and pr_publication_state.authority(current) == pr_publication_state.authority(pr)
            if outcome == "absent-head"
            else pr_publication_state.matches(current, pr)
        )
        if (
            current is None
            or state.owner(fresh) != state.owner(record)
            or not authority_unchanged
            or current.pr_revision != expected_revision
            or not outcome_valid
        ):
            raise ValueError("Creation authority changed during observation; reconciliation refused.")
        at = tracking._now_iso()
        actor = os.environ.get("COPILOT_AGENT_SESSION_ID") or f"user:{getpass.getuser()}"
        current.creation = {
            **current.creation,
            "recovery_contract": CONTRACT,
            "recovery_outcome": outcome,
            "recovery_reason": reason.strip(),
            "recovery_actor": actor,
            "recovery_at": at,
            "recovery_revision": str(expected_revision),
            "recovery_head": head_sha,
            "recovery_upstream": upstream_ref,
        }
        current.state = "abandoned"
        current.closed_at = at
        current.pr_revision += 1
        tracking.save_record(fresh)
        return _result(base, current, already=False)


def _dry_run_result(
    base: dict[str, Any],
    pr: tracking.PRRecord,
    *,
    already: bool,
    outcome: str = "unknown",
    head_sha: str = "",
    upstream_ref: str = "",
) -> dict[str, Any]:
    resolved_outcome = pr.creation.get("recovery_outcome", outcome) if already else outcome
    payload: dict[str, Any] = {
        **base,
        "success": True,
        "dry_run": True,
        "would_reconcile": not already,
        "already_reconciled": already,
        "state": pr.state,
        "proposed_state": "abandoned",
        "pr_id": pr.pr_id,
        "pr_revision": pr.pr_revision,
        "head_sha": head_sha or pr.creation.get("recovery_head", ""),
        "upstream_ref": upstream_ref or pr.creation.get("recovery_upstream", ""),
        "publication_outcome": resolved_outcome,
        "provider_closed": False,
        "claim_released": False,
    }
    if resolved_outcome == "pushed-only":
        payload["remote_branch_preserved"] = True
    elif resolved_outcome == "absent-head":
        payload["remote_branch_absent"] = True
    return payload


def reconcile_creation(
    worktree_id: str,
    config: cfg.Config,
    *,
    creation_id: str,
    expected_revision: int | None,
    reason: str,
    confirm: bool,
    dry_run: bool = False,
    allow_absent_head: bool = False,
) -> dict[str, Any]:
    """Locally retire one ambiguous publishing reservation preserving unknown outcome."""
    base: dict[str, Any] = {"success": False, "worktree_id": worktree_id, "contract": CONTRACT}
    if not (reason or "").strip() or "\0" in (reason or ""):
        return {**base, "error": "pr-reconcile-creation: --reason is required."}
    if dry_run and confirm:
        return {**base, "error": "pr-reconcile-creation: --dry-run cannot be combined with --confirm."}
    if not confirm and not dry_run:
        return {**base, "error": _RECONCILE_WARNING, "needs_confirm": True}
    if (
        not creation_id
        or creation_id != creation_id.strip()
        or "\0" in creation_id
        or type(expected_revision) is not int
        or expected_revision < 0
    ):
        return {
            **base,
            "error": "Local reconciliation requires an exact --creation ID and --expected-revision.",
        }
    path = cfg.tracking_dir(config.repo_name) / f"{worktree_id}.yaml"
    deadline = time.monotonic() + _RECONCILE_BUDGET_SECONDS
    try:
        with (
            repository_identity_scope(),
            git_acquisition_budget.acquisition_budget(deadline, no_replace_objects=True),
            pr_authority.guard(timeout=_remaining_deadline(deadline)),
            pr_publish.metadata_lock(
                worktree_id, project=config.repo_name, timeout=_remaining_deadline(deadline),
            ),
        ):
            record = tracking.load_record(path)
            if record.worktree_id != worktree_id or record.repo != config.repo_name:
                raise ValueError("Owning worktree identity differs from the selected project.")
            candidates = [p for p in record.prs if p.pr_id == creation_id]
            if len(candidates) != 1:
                raise ValueError("The exact local creation ID is missing or ambiguous; reload its status.")
            pr = candidates[0]
            if retired(pr):
                if (
                    pr.creation["owner"] != state.owner(record)
                    or pr.creation["recovery_revision"] != str(expected_revision)
                    or pr.creation["recovery_reason"] != reason.strip()
                ):
                    raise ValueError(
                        "Reconciliation receipt differs from this confirmation; reload its status."
                    )
                if pr.creation.get("recovery_outcome") == "absent-head" and not allow_absent_head:
                    raise ValueError(
                        "Absent-head reconciliation requires caller opt-in (--allow-absent-head)."
                    )
                if dry_run:
                    return _dry_run_result(base, pr, already=True)
                return _result(base, pr, already=True)
            if pr.pr_revision != expected_revision:
                raise ValueError("Creation revision changed; obtain confirmation for its current revision.")
            if state.reserved(pr, record):
                raise ValueError(
                    "Unpublished reserved attempts should use pr-abandon --creation / cancel-creation."
                )
            outcome = _reconcile_outcome(pr, record)
            if outcome is None:
                raise ValueError(
                    "No qualified ambiguous publishing reservation: numbered, prepared, changed, "
                    "or owner-mismatched attempts cannot be locally retired by this contract."
                )
            if outcome == "absent-head" and not allow_absent_head:
                raise ValueError(
                    "Absent-head reconciliation requires caller opt-in (--allow-absent-head); "
                    "pass --allow-absent-head or upgrade the calling frontend before retiring."
                )
            pushed_only = outcome in ("pushed-only", "absent-head")
            extra_commits: tuple[str, ...] = ()
            if pushed_only:
                expected_sha = _pushed_only_expected_sha(pr)
                prepared_sha = pr.creation.get("push_head", "").strip().lower()
                extra_commits = tuple(dict.fromkeys(s for s in (expected_sha, prepared_sha) if s))
            head_sha, upstream_ref = _verify_clean_and_landed(
                record, config, deadline=deadline, extra_commits=extra_commits,
            )
            resolved_outcome = _verify_remote_and_provider(
                record, pr, config, deadline=deadline, pushed_only=pushed_only,
            )
            if dry_run:
                return _dry_run_result(
                    base, pr, already=False, outcome=resolved_outcome,
                    head_sha=head_sha, upstream_ref=upstream_ref,
                )
            with pr_publish.publish_lock(record.worktree_path, acquire_timeout=_remaining_deadline(deadline)):
                if pr_publish.push_identity(pr.creation["remote"], cwd=record.worktree_path) != pr.creation["identity"]:
                    raise ValueError("Creation destination changed during observation; reconciliation refused.")
                if _clean_head(record.worktree_path) != head_sha:
                    raise ValueError("Worktree source changed during observation; reconciliation refused.")
                if pushed_only:
                    local_check = _git(
                        record.worktree_path, "show-ref", "--verify", "--quiet",
                        f"refs/heads/{pr.branch}", check=False,
                    )
                    if local_check.returncode == 0:
                        local_tip = _git(
                            record.worktree_path, "rev-parse", "--verify",
                            f"refs/heads/{pr.branch}^{{commit}}", check=False,
                        )
                        local_sha = str(local_tip.stdout).strip().lower()
                        expected_sha = _pushed_only_expected_sha(pr)
                        allowed_local_shas = {
                            sha for sha in (expected_sha, pr.creation.get("push_head", "").strip().lower())
                            if _is_hex_sha(sha)
                        }
                        valid_local = (
                            local_sha in allowed_local_shas
                            if resolved_outcome == "absent-head"
                            else local_sha == expected_sha
                        )
                        if local_tip.returncode != 0 or not valid_local:
                            raise ValueError("Local PR branch changed during observation; reconciliation refused.")
                    elif local_check.returncode != 1:
                        raise ValueError("Cannot inspect local PR branch during settlement; reconciliation refused.")
                return _settle(
                    base, path, record, pr, expected_revision, reason, head_sha, upstream_ref,
                    outcome=resolved_outcome, deadline=deadline,
                )
    except OwnedCleanupError:
        raise
    except subprocess.TimeoutExpired as exc:
        return {
            **base,
            "error": f"Local creation reconciliation refused: subprocess timed out after {exc.timeout}s",
        }
    except (OSError, ValueError, TimeoutError, yaml.YAMLError, providers.ProviderError, git_ops.GitError) as exc:
        detail = exc.stderr if isinstance(exc, git_ops.GitError) else str(exc)
        return {**base, "error": f"Local creation reconciliation refused: {detail}"}
