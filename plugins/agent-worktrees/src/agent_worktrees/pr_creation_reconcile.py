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


def retired(pr: tracking.PRRecord) -> bool:
    """Recognize only a complete local retirement receipt, never a provider merge."""
    if not getattr(pr, "creation", None):
        return False
    if not (
        set(pr.creation) == state._RESERVATION_KEYS | _RECOVERY_KEYS
        and state._bound(pr)
        and pr.creation.get("phase") == "publishing"
        and pr.creation.get("recovery_contract") == CONTRACT
        and pr.creation.get("recovery_outcome") == "unknown"
        and pr.state == "abandoned"
        and pr.closed_at == pr.creation["recovery_at"]
        and all(pr.creation[k].strip() for k in _RECOVERY_KEYS)
        and pr_publication_state.unpublished(replace(pr, state="creating", closed_at=""))
    ):
        return False
    if not _is_hex_sha(pr.creation["recovery_head"]):
        return False
    revision = pr.creation["recovery_revision"]
    return revision.isascii() and revision.isdecimal() and int(revision) < pr.pr_revision


def _result(base: dict[str, Any], pr: tracking.PRRecord, *, already: bool) -> dict[str, Any]:
    return {
        **base,
        "success": True,
        "state": pr.state,
        "pr_id": pr.pr_id,
        "pr_revision": pr.pr_revision,
        "creation_reconciled": True,
        "already_reconciled": already,
        "publication_outcome": "unknown",
        "provider_closed": False,
        "claim_released": False,
    }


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
    record: tracking.WorktreeRecord, config: cfg.Config, *, deadline: float | None = None,
) -> tuple[str, str]:
    cwd = record.worktree_path
    effective_deadline = deadline if deadline is not None else time.monotonic() + _RECONCILE_BUDGET_SECONDS
    with git_acquisition_budget.acquisition_budget(effective_deadline, no_replace_objects=True):
        head_sha = _clean_head(cwd)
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
            if verdict.ancestor is not None and verdict.landed:
                return head_sha, upstream
    if saw_stale and not checked:
        raise ValueError(
            "Upstream tracking ref is stale relative to the live remote head; "
            "fetch upstream before reconciling."
        )
    if not checked:
        raise ValueError("Cannot verify live upstream default branch head; reconciliation refused.")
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
    record: tracking.WorktreeRecord, pr: tracking.PRRecord, config: cfg.Config,
    *, deadline: float,
) -> None:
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
        destinations = tuple(urls.stdout.splitlines())
        settings = pr_publish._transport_settings(remote, cwd=cwd)
    local = _git(cwd, "show-ref", "--verify", "--quiet", f"refs/heads/{pr.branch}", check=False)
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
    deadline: float,
) -> dict[str, Any]:
    with tracking._RecordLock(path, timeout=min(2.0, _remaining_deadline(deadline)), require_sidecar=True):
        fresh = tracking.load_record(path)
        current = pr_publish._publication_pr(fresh, pr)
        if (
            current is None
            or state.owner(fresh) != state.owner(record)
            or not pr_publication_state.matches(current, pr)
            or current.pr_revision != expected_revision
            or not _legacy_publishing(current, fresh)
        ):
            raise ValueError("Creation authority changed during observation; reconciliation refused.")
        at = tracking._now_iso()
        actor = os.environ.get("COPILOT_AGENT_SESSION_ID") or f"user:{getpass.getuser()}"
        current.creation = {
            **current.creation,
            "recovery_contract": CONTRACT,
            "recovery_outcome": "unknown",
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
    head_sha: str = "",
    upstream_ref: str = "",
) -> dict[str, Any]:
    return {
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
        "publication_outcome": "unknown",
        "provider_closed": False,
        "claim_released": False,
    }


def reconcile_creation(
    worktree_id: str,
    config: cfg.Config,
    *,
    creation_id: str,
    expected_revision: int | None,
    reason: str,
    confirm: bool,
    dry_run: bool = False,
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
                if dry_run:
                    return _dry_run_result(base, pr, already=True)
                return _result(base, pr, already=True)
            if pr.pr_revision != expected_revision:
                raise ValueError("Creation revision changed; obtain confirmation for its current revision.")
            if state.reserved(pr, record):
                raise ValueError(
                    "Unpublished reserved attempts should use pr-abandon --creation / cancel-creation."
                )
            if not _legacy_publishing(pr, record):
                raise ValueError(
                    "No qualified ambiguous publishing reservation: numbered, prepared, changed, "
                    "or owner-mismatched attempts cannot be locally retired by this contract."
                )
            head_sha, upstream_ref = _verify_clean_and_landed(record, config, deadline=deadline)
            _verify_remote_and_provider(record, pr, config, deadline=deadline)
            if dry_run:
                return _dry_run_result(
                    base, pr, already=False, head_sha=head_sha, upstream_ref=upstream_ref,
                )
            with pr_publish.publish_lock(record.worktree_path, acquire_timeout=_remaining_deadline(deadline)):
                if pr_publish.push_identity(pr.creation["remote"], cwd=record.worktree_path) != pr.creation["identity"]:
                    raise ValueError("Creation destination changed during observation; reconciliation refused.")
                if _clean_head(record.worktree_path) != head_sha:
                    raise ValueError("Worktree source changed during observation; reconciliation refused.")
                return _settle(
                    base, path, record, pr, expected_revision, reason, head_sha, upstream_ref,
                    deadline=deadline,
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
