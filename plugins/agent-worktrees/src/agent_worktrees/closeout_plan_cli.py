"""Read-only bottom-up ``closeout-plan`` for a worktree and its full obligation graph (#16129)."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from . import config as cfg
from . import (
    claims_transitive_cli,
    git_ops,
    output,
    reciprocal_presentation,
    session_lease,
    tracking,
    tracking_claims,
    worktree_identity,
)

_AGENT_BOUND_STATES = frozenset({"bound-here", "handed-off"})


def add_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser(
        "closeout-plan",
        help="Emit a read-only bottom-up closeout plan for a worktree and its full obligation graph",
    )
    p.add_argument(
        "--worktree-id",
        default=None,
        help="Target worktree ID (default: current worktree)",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit the closeout plan as JSON",
    )


def _safe_id(value: str | None) -> bool:
    return bool(value) and claims_transitive_cli._is_safe_path_component(value or "")


def _binding_summary(rec: tracking.WorktreeRecord) -> tuple[bool, str | None, str]:
    rr = reciprocal_presentation.derive(rec, [])
    binding = rr.get("binding") if isinstance(rr, dict) else None
    state = str(binding.get("state") or "unbound") if isinstance(binding, dict) else "unbound"
    is_bound = state in _AGENT_BOUND_STATES
    raw_sid = binding.get("session_id") if isinstance(binding, dict) else None
    head_sid = raw_sid if (is_bound and isinstance(raw_sid, str) and raw_sid.strip()) else None
    return is_bound, head_sid, state


def _classify_git_read_only(
    rec: tracking.WorktreeRecord,
    project: str,
) -> tuple[str, int]:
    """Best-effort, strictly read-only local git state (never fetches)."""
    if not rec.worktree_path or not Path(rec.worktree_path).exists():
        return ("missing", 0)
    remote = "origin"
    default_branch = "main"
    try:
        proj_cfg = cfg.load_project_config(project, include_control_plane_related_pr=False)
        remote = proj_cfg.default_repo.remote or "origin"
        default_branch = proj_cfg.default_repo.default_branch or "main"
    except Exception:
        pass
    try:
        info = git_ops.classify_worktree(
            rec.worktree_path,
            rec.branch,
            fetch=False,
            remote=remote,
            default_branch=default_branch,
        )
        return (info.state.value, int(info.dirty or 0))
    except Exception:
        return ("unknown", 0)


def _node_key(machine: str, project: str, worktree_id: str) -> tuple[str, str, str]:
    return (machine, project, worktree_id)


def _step_dict(
    *,
    project: str,
    worktree_id: str,
    role: str,
    category: str,
    safe_automatic: bool,
    summary: str,
    command: str | None,
) -> dict[str, Any]:
    return {
        "project": project,
        "worktree_id": worktree_id,
        "role": role,
        "category": category,
        "safe_automatic": safe_automatic,
        "summary": summary,
        "command": command,
    }


def _collect_node_blockers_and_steps(
    rec: tracking.WorktreeRecord,
    project: str,
    role: str,
    git_state: str,
    dirty_count: int,
    *,
    child_steps_present: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Classify local (non-child-worktree) blockers and emit ordered steps for one node."""
    blockers: list[dict[str, Any]] = []
    steps: list[dict[str, Any]] = []
    wid = rec.worktree_id
    proj_prefix = f"agent-worktrees --project {project}"

    # 1. Active effort binding
    if rec.active_effort is not None:
        blockers.append({
            "code": "active-effort",
            "detail": f"{rec.active_effort.path} ({rec.active_effort.slice})",
            "safe_automatic": False,
        })
        steps.append(_step_dict(
            project=project,
            worktree_id=wid,
            role=role,
            category="reconcile-active-effort",
            safe_automatic=False,
            summary=(
                f"Verify active effort {rec.active_effort.path} "
                f"(slice: {rec.active_effort.slice}) reaches Done before finalizing {wid}"
            ),
            command=f"{proj_prefix} effort-focus show --json",
        ))

    # 2. Local git content state
    if dirty_count > 0 or git_state == "dirty":
        blockers.append({
            "code": "dirty-checkout",
            "detail": f"{dirty_count} uncommitted change(s)",
            "safe_automatic": False,
        })
        steps.append(_step_dict(
            project=project,
            worktree_id=wid,
            role=role,
            category="inspect-dirty-checkout",
            safe_automatic=False,
            summary=f"Review {dirty_count or 'uncommitted'} dirty file(s) in {wid} before finalizing",
            command=f"git -C \"{rec.worktree_path}\" status --short",
        ))
    elif git_state in ("wip", "orphan"):
        blockers.append({
            "code": "unlanded-wip",
            "detail": f"branch git state is {git_state}",
            "safe_automatic": False,
        })
        steps.append(_step_dict(
            project=project,
            worktree_id=wid,
            role=role,
            category="review-unlanded-wip",
            safe_automatic=False,
            summary=f"Review unlanded commits on {wid} ({git_state}): publish/merge or obtain approval before discarding",
            command=f"{proj_prefix} finalize --explain-landing",
        ))

    # 3. Tracked PRs
    open_prs = [pr for pr in rec.prs if pr.state not in ("merged", "closed")]
    if open_prs:
        nums = ", ".join(f"#{pr.number}" if pr.number is not None else "?" for pr in open_prs)
        blockers.append({
            "code": "open-pr",
            "detail": f"PR {nums} still open or unconfirmed",
            "safe_automatic": False,
        })
        steps.append(_step_dict(
            project=project,
            worktree_id=wid,
            role=role,
            category="reconcile-open-pr",
            safe_automatic=False,
            summary=f"Reconcile or land open PR(s) {nums} on {wid}",
            command=f"{proj_prefix} status --json",
        ))
    elif rec.prs and not any(pr.state == "merged" for pr in rec.prs) and git_state not in ("completed", "missing") and rec.status != "finalized":
        nums = ", ".join(f"#{pr.number}" if pr.number is not None else "?" for pr in rec.prs)
        blockers.append({
            "code": "closed-unmerged-pr",
            "detail": f"PR {nums} closed without merging",
            "safe_automatic": False,
        })
        steps.append(_step_dict(
            project=project,
            worktree_id=wid,
            role=role,
            category="review-closed-unmerged-pr",
            safe_automatic=False,
            summary=f"Confirm disposition of closed-unmerged PR(s) {nums} on {wid}",
            command=f"{proj_prefix} finalize --explain-landing",
        ))

    # 4. Outbound claims (non-worktree + at-rest worktree claims)
    at_rest_non_session: list[tracking_claims.ResourceClaim] = []
    expired_session_claims: list[tracking_claims.ResourceClaim] = []
    live_session_claims: list[tracking_claims.ResourceClaim] = []
    other_unsettled: list[tracking_claims.ResourceClaim] = []

    for claim in rec.resources:
        if not (claim.is_live or claim.is_unsettled):
            continue
        if claim.kind == "worktree" and claim.is_unsettled:
            # Active child worktree claims are traversed as graph edges.
            continue
        if claim.kind == "session":
            if session_lease.expired_finalized_self_claim(rec, claim):
                expired_session_claims.append(claim)
            else:
                live_session_claims.append(claim)
        elif claim.is_at_rest and not claim.has_producer:
            at_rest_non_session.append(claim)
        else:
            other_unsettled.append(claim)

    if at_rest_non_session:
        blockers.append({
            "code": "at-rest-claims",
            "count": len(at_rest_non_session),
            "detail": f"{len(at_rest_non_session)} lingering at-rest claim(s) ready to release",
            "safe_automatic": True,
        })
        steps.append(_step_dict(
            project=project,
            worktree_id=wid,
            role=role,
            category="reconcile-at-rest-claims",
            safe_automatic=True,
            summary=f"Release {len(at_rest_non_session)} lingering at-rest claim(s) on {wid}",
            command=f"{proj_prefix} claims reconcile-at-rest --worktree-id {wid} --apply",
        ))

    if expired_session_claims:
        blockers.append({
            "code": "expired-self-session-claims",
            "count": len(expired_session_claims),
            "detail": f"{len(expired_session_claims)} expired finalized self-session lease(s)",
            "safe_automatic": True,
        })
        steps.append(_step_dict(
            project=project,
            worktree_id=wid,
            role=role,
            category="sweep-expired-session-claims",
            safe_automatic=True,
            summary=f"Sweep {len(expired_session_claims)} expired self-session claim(s) on {wid}",
            command=f"{proj_prefix} claims sweep --apply",
        ))

    if live_session_claims and rec.status == "finalized":
        blockers.append({
            "code": "live-session-claims",
            "count": len(live_session_claims),
            "detail": f"{len(live_session_claims)} non-expired session claim(s) still held on finalized record",
            "safe_automatic": False,
        })
        steps.append(_step_dict(
            project=project,
            worktree_id=wid,
            role=role,
            category="inspect-session-claims",
            safe_automatic=False,
            summary=f"Confirm session(s) on finalized {wid} have exited or wait for lease expiry",
            command=f"{proj_prefix} claims show --worktree-id {wid} --json",
        ))

    for claim in other_unsettled:
        if claim.kind == "pr":
            blockers.append({
                "code": "pr-claim",
                "ref": claim.ref,
                "detail": f"unsettled PR claim {claim.ref}",
                "safe_automatic": False,
            })
            steps.append(_step_dict(
                project=project,
                worktree_id=wid,
                role=role,
                category="reconcile-pr-claim",
                safe_automatic=False,
                summary=f"Verify PR {claim.ref} is merged and settle its claim on {wid}",
                command=f"{proj_prefix} claims sweep",
            ))
        elif claim.kind == "task":
            blockers.append({
                "code": "dispatch-task-claim",
                "ref": claim.ref,
                "detail": f"unsettled dispatch task {claim.ref}",
                "safe_automatic": False,
            })
            steps.append(_step_dict(
                project=project,
                worktree_id=wid,
                role=role,
                category="inspect-dispatch-task",
                safe_automatic=False,
                summary=f"Inspect and settle dispatch task {claim.ref} held by {wid}",
                command=f"agent-dispatch show {claim.ref}",
            ))
        else:
            blockers.append({
                "code": f"{claim.kind}-claim",
                "ref": claim.ref,
                "detail": f"unsettled {claim.kind} claim {claim.ref}",
                "safe_automatic": False,
            })
            steps.append(_step_dict(
                project=project,
                worktree_id=wid,
                role=role,
                category="inspect-external-claim",
                safe_automatic=False,
                summary=f"Inspect and settle {claim.kind} claim {claim.ref} held by {wid}",
                command=f"{proj_prefix} claims show --worktree-id {wid} --json",
            ))

    # 5. Open and legacy follow-ups
    open_items = [fu for fu in rec.follow_ups if fu.is_effective_open]
    if open_items:
        blockers.append({
            "code": "open-follow-ups",
            "count": len(open_items),
            "ids": [fu.id for fu in open_items],
            "detail": f"{len(open_items)} open itemized follow-up(s)",
            "safe_automatic": False,
        })
        steps.append(_step_dict(
            project=project,
            worktree_id=wid,
            role=role,
            category="resolve-follow-ups",
            safe_automatic=False,
            summary=f"Inspect and resolve/dismiss {len(open_items)} open follow-up(s) on {wid}",
            command=f"{proj_prefix} follow-ups {wid} --json",
        ))
    elif rec.follow_up:
        blockers.append({
            "code": "legacy-follow-up",
            "count": 1,
            "detail": "legacy boolean follow_up=true with empty follow_ups list",
            "safe_automatic": False,
        })
        steps.append(_step_dict(
            project=project,
            worktree_id=wid,
            role=role,
            category="resolve-legacy-follow-up",
            safe_automatic=False,
            summary=f"Inspect legacy follow_up provenance on {wid} and resolve or dismiss once verified",
            command=f"{proj_prefix} follow-ups {wid} --json",
        ))

    # 6. Finalize step when not yet finalized
    has_manual_blocker = any(not b.get("safe_automatic", False) for b in blockers)
    if rec.status != "finalized":
        steps.append(_step_dict(
            project=project,
            worktree_id=wid,
            role=role,
            category="finalize-worktree",
            safe_automatic=(not has_manual_blocker and not child_steps_present),
            summary=f"Finalize {role} worktree {wid} in {project}",
            command=f"{proj_prefix} finalize",
        ))

    # 7. Cleanup step (joint --paired for harness pairs; ordinary cleanup for unpaired children/roots;
    # companions are removed jointly with their harness parent, not independently).
    if role != "companion":
        if rec.is_paired and rec.pair_role == "harness" and rec.pair_kind == "worktree":
            steps.append(_step_dict(
                project=project,
                worktree_id=wid,
                role=role,
                category="joint-paired-cleanup",
                safe_automatic=(not has_manual_blocker and not child_steps_present),
                summary=f"Remove finalized harness/knowledge pair together for {wid}",
                command=f"{proj_prefix} cleanup --worktree-id {wid} --paired --json",
            ))
        elif not rec.is_paired:
            steps.append(_step_dict(
                project=project,
                worktree_id=wid,
                role=role,
                category="cleanup-worktree",
                safe_automatic=(not has_manual_blocker and not child_steps_present),
                summary=f"Remove finalized checkout for {wid}",
                command=f"{proj_prefix} cleanup --worktree-id {wid} --json",
            ))

    return blockers, steps


def build_closeout_plan(
    worktree_id: str,
    project: str,
    *,
    machine: str,
) -> dict[str, Any]:
    """Build a read-only topological bottom-up closeout plan for ``worktree_id``."""
    visiting: set[tuple[str, str, str]] = set()
    visited: set[tuple[str, str, str]] = set()
    nodes: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    ordered_steps: list[dict[str, Any]] = []

    def _load_local(proj: str, wid: str) -> tuple[tracking.WorktreeRecord | None, str | None]:
        if not _safe_id(proj) or not _safe_id(wid):
            return None, "unsafe project or worktree identifier"
        try:
            rec_path = cfg.project_dir(proj) / "worktrees" / f"{wid}.yaml"
        except Exception as exc:
            return None, f"project state root unavailable: {exc}"
        if not rec_path.exists():
            return None, "tracking record not found"
        try:
            return tracking.load_record(rec_path), None
        except Exception as exc:
            return None, f"tracking record unreadable: {exc}"

    def _visit(proj: str, wid: str, *, role: str, chain: tuple[str, ...]) -> bool:
        """Post-order DFS over children and paired companion. Returns True if any unresolved/manual work exists."""
        key = _node_key(machine, proj, wid)
        here = chain + (f"{proj}/{wid}",)
        if key in visiting:
            unresolved.append({
                "path": list(here),
                "ref": f"{machine}/{proj}/{wid}",
                "category": "cycle-detected",
                "reason": "cyclic worktree claim edge",
            })
            return True
        if key in visited:
            return False
        visiting.add(key)

        rec, load_err = _load_local(proj, wid)
        if rec is None:
            unresolved.append({
                "path": list(here),
                "ref": f"{machine}/{proj}/{wid}",
                "category": "missing-or-unreadable-record",
                "reason": load_err or "record unavailable",
            })
            visiting.remove(key)
            visited.add(key)
            return True

        child_had_steps = False
        child_refs: list[tuple[str, str, str]] = []  # (child_proj, child_wid, child_role)
        seen_edges: set[tuple[str, str]] = set()

        # Traverse active outbound worktree claims first (excluding paired companion,
        # which is handled right after ordinary children so the pair settles cleanly).
        pair_edge: tuple[str, str] | None = None
        if rec.is_paired and rec.pair_role == "harness" and rec.pair_ref:
            parsed_pair = tracking_claims.parse_claim_ref(rec.pair_ref)
            if (
                parsed_pair is not None
                and parsed_pair.is_qualified
                and parsed_pair.project
                and (not parsed_pair.machine or parsed_pair.machine == machine)
            ):
                pair_edge = (parsed_pair.project, parsed_pair.worktree_id)

        for claim in rec.resources:
            if claim.kind != "worktree" or not claim.is_unsettled:
                continue
            parsed = tracking_claims.parse_claim_ref(claim.ref)
            if parsed is None or not parsed.is_qualified or not parsed.project:
                unresolved.append({
                    "path": list(here),
                    "ref": claim.ref,
                    "category": "unqualified-worktree-claim",
                    "reason": "cannot resolve unqualified worktree claim ref",
                })
                child_had_steps = True
                continue
            if parsed.machine and parsed.machine != machine:
                unresolved.append({
                    "path": list(here),
                    "ref": claim.ref,
                    "category": "cross-machine-child",
                    "reason": f"child worktree lives on another machine ({parsed.machine})",
                })
                ordered_steps.append(_step_dict(
                    project=parsed.project,
                    worktree_id=parsed.worktree_id,
                    role="child",
                    category="cross-machine-child",
                    safe_automatic=False,
                    summary=f"Close out remote child {claim.ref} on {parsed.machine} before finalizing {wid}",
                    command=None,
                ))
                child_had_steps = True
                continue
            edge = (parsed.project, parsed.worktree_id)
            if pair_edge is not None and edge == pair_edge:
                continue
            if edge not in seen_edges:
                seen_edges.add(edge)
                child_refs.append((parsed.project, parsed.worktree_id, "child"))

        if pair_edge is not None and pair_edge not in seen_edges:
            seen_edges.add(pair_edge)
            child_refs.append((pair_edge[0], pair_edge[1], "companion"))

        for c_proj, c_wid, c_role in child_refs:
            before_count = len(ordered_steps)
            sub_blocked = _visit(c_proj, c_wid, role=c_role, chain=here)
            if sub_blocked or len(ordered_steps) > before_count:
                child_had_steps = True

        git_state, dirty_count = _classify_git_read_only(rec, proj)
        agent_bound, head_sid, binding_state = _binding_summary(rec)
        blockers, node_steps = _collect_node_blockers_and_steps(
            rec,
            proj,
            role,
            git_state,
            dirty_count,
            child_steps_present=child_had_steps,
        )
        ordered_steps.extend(node_steps)
        nodes.append({
            "project": proj,
            "worktree_id": wid,
            "role": role,
            "status": rec.status,
            "git_state": git_state,
            "dirty": dirty_count,
            "agent_bound": agent_bound,
            "head_session_id": head_sid,
            "binding_state": binding_state,
            "owner_ref": rec.owner_ref,
            "is_paired": bool(rec.is_paired),
            "pair_role": rec.pair_role,
            "blockers": blockers,
        })

        visiting.remove(key)
        visited.add(key)
        return bool(blockers) or child_had_steps

    root_rec, root_err = _load_local(project, worktree_id)
    if root_rec is None:
        raise FileNotFoundError(f"worktree not found: {project}/{worktree_id} ({root_err})")

    _visit(project, worktree_id, role="root", chain=())
    for idx, step in enumerate(ordered_steps, start=1):
        step["order"] = idx

    total_blockers = sum(len(node["blockers"]) for node in nodes) + len(unresolved)
    ready_to_finalize = (
        total_blockers == 0
        and root_rec.status != "finalized"
        and all(node["status"] == "finalized" for node in nodes if node["role"] != "root")
    )
    return {
        "version": 1,
        "root": {"machine": machine, "project": project, "worktree_id": worktree_id},
        "ready_to_finalize": ready_to_finalize,
        "blocker_count": total_blockers,
        "unresolved_count": len(unresolved),
        "nodes": nodes,
        "unresolved": unresolved,
        "steps": ordered_steps,
    }


def cmd_closeout_plan(args: argparse.Namespace) -> int:
    """``agent-worktrees closeout-plan [--worktree-id ID] [--json]``."""
    config = cfg.load_config()
    raw_wid = getattr(args, "worktree_id", None)
    wt_id = worktree_identity._infer_worktree_id(raw_wid, config)
    if not wt_id or not _safe_id(wt_id):
        msg = f"closeout-plan: invalid or unresolved worktree id: {raw_wid or wt_id!r}"
        if getattr(args, "json", False):
            return output._json_error(msg, 2)
        output.err(msg)
        return 2

    project = cfg.active_project() or config.repo_name
    try:
        plan = build_closeout_plan(wt_id, project, machine=config.machine)
    except FileNotFoundError as exc:
        if getattr(args, "json", False):
            return output._json_error(str(exc), 1)
        output.err(str(exc))
        return 1

    if getattr(args, "json", False):
        output._json_output(plan)
        return 0

    print(
        f"Closeout plan for {project}/{wt_id} "
        f"({len(plan['nodes'])} worktree(s), {plan['blocker_count']} blocker(s), "
        f"{plan['unresolved_count']} unresolved)"
    )
    if plan["unresolved"]:
        print("  Unresolved edges:")
        for item in plan["unresolved"]:
            print(f"    - [{item['category']}] {item['ref']}: {item['reason']}")
    if not plan["steps"]:
        print("  Already finalized with no remaining closeout steps.")
        return 0
    print("  Bottom-up steps:")
    for step in plan["steps"]:
        tag = "auto" if step["safe_automatic"] else "review"
        print(f"    {step['order']}. [{tag}] ({step['role']} {step['project']}/{step['worktree_id']}) {step['summary']}")
        if step["command"]:
            print(f"       $ {step['command']}")
    return 0
