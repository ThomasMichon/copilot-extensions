"""Explicit publication of intentionally rewritten, exclusively owned PR history."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

from . import activity, config as cfg, git_ops, hooks, output, pr_authority, pr_break_glass, pr_publication_state, pr_publish, pr_recovery, pr_recovery_plan, providers, publication_deadline, tracking
from .config import Config
from .providers.attribution import BranchLeakError, validate_effective_head
from .providers.base import ProviderError, PullResult
from .providers.pr_source import same_repository


def observe_pr(config: Config, pr: tracking.PRRecord) -> PullResult:
    if pr.number is None:
        raise ValueError("Cannot observe an unnumbered PR.")
    prcfg = config.default_repo.pr
    if pr.provider and pr.provider != prcfg.provider:
        raise ValueError("Tracked PR provider differs from configuration; refusing credential resolution.")
    provider = providers.get_provider(pr.provider or prcfg.provider)
    return provider.get_pull(
        pr.repo, int(pr.number), api_base=prcfg.api_base,
        token=providers.account_token_for_slug(pr.repo, prcfg),
    )


def legacy_identity(pr: tracking.PRRecord, cwd: str) -> str:
    if pr.head_identity:
        return pr.head_identity
    match = re.fullmatch(r"(https://[^?#]+)/(?:pull|pulls|pullrequest)/(\d+)", pr.url)
    if match and pr.number is not None and int(match[2]) == pr.number:
        return pr_publish._identity(match[1], cwd)
    return ""


def _provider_destination_matches(
    observed_head_url: str, destination_identity: str, destination_url: str,
    config: Config, pr: tracking.PRRecord, cwd: str,
) -> bool:
    """Match provider head URLs while preserving public GitHub's ssh.github.com:443 alias."""
    provider_name = pr.provider or config.default_repo.pr.provider
    effective = destination_identity
    if provider_name == "github":
        endpoint = providers.get_provider(provider_name).authority_endpoint(config.default_repo.pr.api_base)
        if endpoint.removesuffix(":443") == "github.com":
            parsed = urlsplit(destination_url)
            if parsed.scheme == "ssh" and (parsed.hostname or "").lower() == "ssh.github.com" and parsed.port == 443:
                effective = pr_publish._identity("https://github.com" + parsed.path, cwd)
    return same_repository(pr_publish._identity(observed_head_url, cwd), effective, provider_name)


def _exclusive_owner_rewrite(
    worktree_id: str, pr: tracking.PRRecord, *, recovery: bool, allow_feature_head: bool = False,
) -> bool:
    """True when the verified owning worktree explicitly rewrites its own private PR head."""
    return (
        not recovery
        and not allow_feature_head
        and pr.rewrite_owner == f"{worktree_id}:{pr.branch}"
        and bool(pr.rewrite_identity)
        and pr.branch.endswith("-" + git_ops.worktree_suffix(worktree_id))
    )


def _validate(worktree_id: str, config: Config, record: tracking.WorktreeRecord | None,
              cwd: str, *, recovery: bool = False, pr: tracking.PRRecord | None = None,
              allow_feature_head: bool = False) -> tracking.PRRecord:
    repo = config.default_repo
    if pr is None:
        pr = record.active_pr() if record else None
    states = ("open", "active", "creating") if recovery else ("open", "active")
    if not repo.pr.enabled or record is None or pr is None or pr.state not in states:
        raise ValueError("--rewrite-pr requires an open tracked PR, never direct/shared publication.")
    if pr.provider and pr.provider != repo.pr.provider:
        raise ValueError("Tracked PR provider differs from configuration; refusing credential resolution.")
    branch = f"worktree/{worktree_id}"
    # A legacy record may store the worktree branch as the bare worktree id
    # instead of 'worktree/<id>' -- pr_rebase.verify() already normalizes
    # this form; recognize the same equivalence here, without relaxing any
    # other authority check.
    owning_branch = branch if record.branch == worktree_id else record.branch
    current_branch = git_ops._get_current_branch_safe(cwd)
    # A tracked private-head checkout (HEAD on the PR's own feature branch,
    # not the worktree branch) is a supported source for routine settlement
    # only -- it never grants --rewrite-pr's history-replacement authority.
    on_owning_head = current_branch == branch or (allow_feature_head and current_branch == pr.branch)
    if (record.worktree_id != worktree_id or record.repo.lower() != config.repo_name.lower() or owning_branch != branch
            or Path(record.worktree_path).resolve() != Path(cwd).resolve()
            or not on_owning_head):
        raise ValueError("--rewrite-pr requires the owning worktree on its recorded worktree branch.")
    if pr.repo and pr.repo.lower() != (git_ops.remote_slug(repo.remote, cwd=cwd) or "").lower():
        raise ValueError("Tracked PR belongs to another repository; nothing was pushed.")
    if not recovery and (pr.rewrite_owner != f"{worktree_id}:{pr.branch}" or not pr.rewrite_identity):
        if (pr.rewrite_owner or pr.rewrite_identity
                or not legacy_identity(pr, cwd) or pr.number is None or not pr.url):
            raise ValueError("Missing publication ownership or compatible legacy evidence; inspect the tracked PR.")
    from .pr_custom_head import saved_attestation
    if (pr.branch in {repo.default_branch, "main", "master", "dev", branch, *hooks._protected_branches(cwd)}
            or (not recovery and not pr.branch.endswith("-" + git_ops.worktree_suffix(worktree_id))
                and not saved_attestation(record, repo, pr, pr.head_sha))
            or "/" not in pr.branch
            or pr.branch.startswith(("worktree/", "release/"))):
        raise ValueError("--rewrite-pr only rewrites a worktree-scoped private PR head.")
    exclusive_owner = _exclusive_owner_rewrite(worktree_id, pr, recovery=recovery, allow_feature_head=allow_feature_head)
    if not exclusive_owner and not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", pr.head_sha):
        raise ValueError("--rewrite-pr requires the previously recorded full expected-head SHA.")
    if recovery and (pr.number is None or not pr.repo):
        raise ValueError("PR recovery requires an existing numbered PR, never new-PR creation.")
    if any(p is not pr and p.branch == pr.branch and not tracking._pr_is_terminal(p)
           and not (recovery and (p.number, p.repo, p.provider) == (pr.number, pr.repo, pr.provider))
           for p in record.prs):
        raise ValueError("Another live PR in this worktree shares the head; it cannot be rewritten.")
    if not recovery:
        pr_authority.assert_exclusive(config, record, pr, identity=pr.rewrite_identity or legacy_identity(pr, cwd))
    validate_effective_head(
        pr.branch, worktree_id=worktree_id,
        machine=(config.machine, record.machine, record.execution_machine),
        source_attribution=repo.pr.source_attribution,
        record=record, source_attribution_configured=repo.pr.source_attribution_configured,
    )
    return pr


def push_changes(worktree_id: str, config: Config, record: tracking.WorktreeRecord | None,
                 *, dry_run: bool = False, recovery_reason: str | None = None,
                 confirmation: str | None = None) -> bool:
    """Publish as-is without a lease for an exclusive owner; other rewrites keep exact leases."""
    from .finalize_lock import FinalizeLock

    repo = config.default_repo
    cwd = record.worktree_path if record else str(Path(repo.worktree_root) / worktree_id)
    if not Path(cwd).is_dir():
        output.err(f"Worktree path not found: {cwd}")
        return False
    budget = publication_deadline.lifecycle_budget(repo.pr)
    lock = FinalizeLock(
        Path(repo.worktree_root) / ".finalize.lock", timeout=budget, stale_after=budget,
    )
    audit: pr_break_glass.RecoveryAudit | None = None
    remote_published = False
    publication_settled = False
    try:
        lock.acquire()
    except TimeoutError:
        output.err("Timed out waiting for finalization lock.")
        return False
    try:
        wait = publication_deadline.lock_wait(repo.pr.push_timeout_seconds)
        with pr_authority.guard(timeout=wait), pr_publish.publish_lock(
            cwd, push_timeout_seconds=repo.pr.push_timeout_seconds,
        ), pr_publish.metadata_lock(worktree_id, project=config.repo_name, timeout=wait):
            # Re-read after admission so a concurrent set-pr or publication cannot
            # change which PR the request authorizes.
            path = cfg.tracking_dir(config.repo_name) / f"{worktree_id}.yaml"
            fresh = tracking.load_record(path) if path.exists() else None
            expected_pr = record.active_pr() if record is not None else None
            if (fresh is None or expected_pr is None
                    or not pr_publication_state.matches(fresh.active_pr(), expected_pr)):
                raise ValueError("Tracked PR changed while preparing the rewrite; nothing was pushed.")
            recovery = recovery_reason is not None
            pr = _validate(worktree_id, config, fresh, cwd, recovery=recovery)
            exclusive_owner = _exclusive_owner_rewrite(worktree_id, pr, recovery=recovery)
            legacy_revalidation = not pr.rewrite_owner and pr.pr_revision > 0
            target = pr_publish.push_target(repo, pr, cwd)
            if target is None:
                raise ValueError(pr_publish.UNREADABLE_REMOTE)
            fetch_proc, _, destination = pr_publish._remote_snapshot(target.remote, cwd=cwd)
            destination_url = fetch_proc.stdout.rstrip("\r\n") if fetch_proc.returncode == 0 else ""
            identity, slug = destination.head_identity, destination.head_repo
            if not identity or not slug:
                raise ValueError(pr_publish.REPOINTED)
            if ((not recovery or pr.rewrite_identity)
                    and identity != (pr.rewrite_identity or legacy_identity(pr, cwd))):
                raise ValueError("PR publication destination changed; nothing was pushed.")
            observed = None
            if pr.number:
                observed = observe_pr(config, pr)
                if observed.merged or observed.state.lower() != "open":
                    if exclusive_owner:
                        raise ValueError("Provider PR is not open; inspect and reconcile it.")
                    raise ValueError("Provider PR is not open at the recorded head; inspect and reconcile it.")
                if not recovery and not exclusive_owner and observed.head_sha != pr.head_sha:
                    raise ValueError("Provider PR is not open at the recorded head; inspect and reconcile it.")
                if exclusive_owner and (
                    (observed.number is not None and observed.number != pr.number)
                    or (observed.head_ref and observed.head_ref != pr.branch)
                    or (observed.head_url and not _provider_destination_matches(
                        observed.head_url, identity, destination_url, config, pr, cwd,
                    ))
                ):
                    raise ValueError("Provider did not confirm this exact PR head and destination; nothing was pushed.")
                if (recovery or legacy_revalidation) and (
                    observed.number != pr.number or observed.head_ref != pr.branch
                    or not observed.head_url
                    or not _provider_destination_matches(
                        observed.head_url, identity, destination_url, config, pr, cwd,
                    )
                ):
                    raise ValueError("Provider did not confirm this exact PR head and destination; nothing was pushed.")
            remote_tip = None
            if not exclusive_owner:
                remote_tip = pr_publish._tip(target.remote, pr.branch, cwd)
                if recovery:
                    if not remote_tip or observed is None or observed.head_sha != remote_tip:
                        raise ValueError("Provider and remote must agree on the exact recovery PR head.")
                elif remote_tip != pr.head_sha:
                    raise ValueError("PR remote head no longer matches the recorded lease; inspect and reconcile it.")
                if not recovery and not pr.branch.endswith("-" + git_ops.worktree_suffix(worktree_id)):
                    from .pr_custom_head import verify_attested
                    if not verify_attested(fresh, repo, pr, target.remote, pr.head_sha, cwd=cwd,
                                           config=config, observed=observed, remote_tip=remote_tip):
                        raise ValueError("Custom PR head lacks exact saved and live publication ownership.")
            if not git_ops.is_clean(cwd=cwd):
                raise ValueError("Working tree has uncommitted changes; commit them before --rewrite-pr.")
            head_sha = git_ops.git(
                "--no-replace-objects", "rev-parse", "--verify", f"refs/heads/{fresh.branch}",
                cwd=cwd, isolated_repository=True,
            ).stdout.strip()
            approved = None
            if recovery_reason is not None:
                if pr.number is None:
                    raise ValueError("Recovery requires a numbered existing PR.")
                assert remote_tip is not None
                waived = pr_authority.assert_exclusive(
                    config, fresh, pr, recovery=True, destination_identity=identity,
                )
                operation = pr_recovery_plan.build(
                    config, fresh, pr, source_head=head_sha, expected_head=remote_tip,
                    identity=identity, cwd=cwd,
                    overrides=("historical ownership attestation", "private-head suffix", "replay journal", *waived),
                )
                approved = pr_break_glass.confirm(operation, recovery_reason, confirmation)
            if dry_run:
                action = approved.operation.action if approved is not None else "rewrite"
                if exclusive_owner:
                    print(f"[dry-run] Would {action} exclusively owned {target.remote}/{pr.branch} without a lease.")
                else:
                    print(f"[dry-run] Would {action} {target.remote}/{pr.branch} with exact lease {remote_tip}.")
                if approved is not None:
                    preview = approved.preview(target.remote)
                    pr_break_glass.last_preview.set(preview)
                    print(f"[dry-run] Recovery preview fingerprint: {approved.confirmation}")
                    print(json.dumps(preview, sort_keys=True, indent=2))
                return True
            if approved is not None:
                assert remote_tip is not None
                git_dir = Path(git_ops.git(
                    "rev-parse", "--absolute-git-dir", cwd=cwd, isolated_repository=True,
                ).stdout.strip())
                audit = pr_break_glass.begin_audit(
                    git_dir, approved, pr_break_glass.invocation_attribution(),
                    saved_publication=pr_recovery_plan.saved_publication(pr),
                )
                if not git_ops.ref_exists(remote_tip, cwd=cwd):
                    try:
                        git_ops.git(
                            "--no-replace-objects", "fetch", "--no-tags", target.remote,
                            f"refs/heads/{pr.branch}", cwd=cwd, isolated_repository=True,
                            timeout=git_ops.DEFAULT_FETCH_TIMEOUT, kill_tree=True,
                        )
                    except subprocess.TimeoutExpired as exc:
                        raise TimeoutError("Recovery published-head fetch timed out; nothing was pushed.") from exc
                point = pr_recovery.retain_rewrite(
                    worktree_id, fresh.branch, head_sha, replace(pr, head_sha=remote_tip), cwd=cwd,
                )
                audit.retained(point.local_ref, point.published_ref)
                output.warn("Owning-worktree recovery overrides historical ownership proof; "
                            "exact-lease and normal merge gates remain.")
                print(f"Recovery commits retained: source={point.local_ref}, published={point.published_ref}")
                _validate(worktree_id, config, fresh, cwd, recovery=True)
                pr_recovery_plan.revalidate(
                    config, fresh, pr, approved.operation, remote=target.remote,
                    observe=observe_pr, cwd=cwd,
                )
                if approved.operation.action == "settle-publication":
                    pr_publish.record_reconciled_head(
                        config, fresh, pr, remote_tip, rebase_base_sha=approved.operation.rebase_base_sha,
                    )
                    publication_settled = True
                    audit.finish("succeeded")
                    activity.log_event("pr_publication_reconciled", worktree_id=worktree_id, branch=pr.branch)
                    output.ok(f"Settled proven publication of PR head '{pr.branch}'; no push or PR edit.")
                    return True
            if not recovery and not pr.rewrite_owner:
                error = pr_publish.record_rewrite_ownership(config, fresh, pr, pr.branch, pr.head_sha, identity)
                if error:
                    raise ValueError(error)
            if repo.pr.head_scheme == "snapshot":
                refused = git_ops.force_branch(pr.branch, head_sha, cwd=cwd, config=config)
                if refused:
                    raise ValueError(refused)
            # Pin the source object as well as the destination: even a concurrent
            # local checkout cannot substitute another branch during hook execution.
            with hooks.allow_pr_push():
                result = pr_publish.push_checked(
                    fresh, target.remote, f"{head_sha}:refs/heads/{pr.branch}", cwd=cwd,
                    expected_head_repo=slug, expected_head_identity=identity,
                    force_with_lease_expect=remote_tip, force=exclusive_owner, allow_history_rewrite=True,
                    strict_lease=recovery, repo=repo,
                    timeout=publication_deadline.configured(repo.pr),
                )
            if not result:
                if audit is None:
                    output.err(f"PR rewrite failed.{result.failure_detail}")
                    return False
                observed_tip = pr_publish._tip(target.remote, pr.branch, cwd)
                if observed_tip != head_sha:
                    definite_failure = observed_tip == remote_tip
                    audit.finish("failed" if definite_failure else "unknown")
                    output.err(
                        f"PR rewrite failed.{result.failure_detail}" if definite_failure else
                        "Recovery transport outcome is unknown; remote head needs reconciliation. "
                        "Do not repeat the push."
                    )
                    return False
                output.warn("Transport reported failure, but the exact remote ref confirms the approved commit.")
            remote_published = True
            pr_publish.record_pushed_head(
                config, fresh, worktree_id, pr, head_sha,
                remote=target.remote, head_repo=slug, head_identity=identity,
            )
            activity.log_event("pr_history_rewritten", worktree_id=worktree_id, branch=pr.branch)
            if audit is not None:
                audit.finish("succeeded")
            output.ok(
                f"Explicitly rewrote PR head '{pr.branch}' using its exact bound lease."
                if recovery else
                f"Explicitly rewrote exclusively owned PR head '{pr.branch}'."
                if exclusive_owner else
                f"Explicitly rewrote PR head '{pr.branch}' using its exact recorded lease."
            )
            return True
    except pr_break_glass.ConfirmationRequired:
        raise
    except (ValueError, BranchLeakError, TimeoutError, git_ops.GitError, ProviderError, OSError) as exc:
        if audit is not None and audit.outcome == "attempted":
            try:
                audit.finish("succeeded" if remote_published or publication_settled else "failed")
            except OSError as audit_error:
                output.err(f"Recovery audit completion failed: {audit_error}")
        prefix = "Remote head was published; persistence/audit needs reconciliation: " if remote_published else ""
        if publication_settled:
            prefix = "Publication bookkeeping was settled without a push; audit needs reconciliation: "
        output.err(prefix + str(exc))
        return False
    finally:
        lock.release()
