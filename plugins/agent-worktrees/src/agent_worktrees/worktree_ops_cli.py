"""Create/run/sync worktree operation surfaces extracted from ``__main__``."""

from __future__ import annotations
from typing import cast

from typing import Any, TYPE_CHECKING
from collections.abc import Callable
from types import ModuleType
import argparse


from .worktree_creation import LaunchSeedStagingFailure
from .creation_requests import CreationRequestFailure, validate_create_cli_args

import json
import os
import secrets
import subprocess
import sys
from pathlib import Path

from . import (
    activity, claim_history, claims_cli, config as cfg, execution_spaces, finalize as fin,
    git_ops, managed_worktree_guard as remove_guard, obligations, output, project_state,
    reap_cli, session_model_state, sessions, tracking, worktree_git_facts, worktree_identity,
)

if TYPE_CHECKING:
    from . import tracking_claims as claim_api
else:
    claim_api = tracking


def _core() -> ModuleType:
    from . import __main__ as core

    return core


def _core_helper(name: str, local: Callable[..., Any]) -> Callable[..., Any]:
    candidate = vars(_core()).get(name)
    if callable(candidate) and candidate is not local:
        return cast(Callable[..., Any], candidate)
    return local


def _build_active_paths(*args: Any, **kwargs: Any) -> set[str]:
    return cast(set[str], _core()._build_active_paths(*args, **kwargs))


def _create_worktree_core(*args: Any, **kwargs: Any) -> Any:
    return _core()._create_worktree_core(*args, **kwargs)


def _infer_worktree_id_from_cwd(*args: Any, **kwargs: Any) -> str | None:
    return cast(str | None, _core()._infer_worktree_id_from_cwd(*args, **kwargs))


def _remove_managed_worktree(*args: Any, **kwargs: Any) -> Any:
    return reap_cli._remove_managed_worktree(*args, **kwargs)


def add_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    move = sub.add_parser("move", help="Inspect or apply an identity-preserving inactive checkout relocation")
    move.add_argument("worktree_id", nargs="?")
    move.add_argument("--to", dest="destination")
    effects = move.add_mutually_exclusive_group()
    effects.add_argument("--apply", action="store_true", help="Apply the inspected move (default: read-only plan)")
    effects.add_argument("--abort", action="store_true", help="Cancel a pre-publication move, preserving the source")
    effects.add_argument(
        "--check-live", action="store_true",
        help="Explicit bounded live admission without copying; may refresh mux activity and acquire owner locks",
    )
    move.add_argument("--capabilities", action="store_true")
    move.add_argument("--json", action="store_true")
    p = sub.add_parser(
        "create",
        help="Create a worktree programmatically (no launch, no mux) -- the "
        "path for agents/daemons; prints id + dir (add --json for a plan)",
    )
    p.add_argument(
        "--creation-key",
        default=None,
        help="Opaque logical allocation identity; replay returns the original "
        "worktree, while changed facts, pending effects, or terminal results refuse",
    )
    p.add_argument("--machine", default=None, help="Destination registered execution space (default: local)")
    p.add_argument("--repo", default=None, help="Destination repository (default: original CWD repository)")
    p.add_argument(
        "--creation-request-id", default=None,
        help="Recover an existing remote allocation by its retained origin request ID; never reserve a new one",
    )
    kinds = p.add_mutually_exclusive_group()
    kinds.add_argument("--bridge", action="store_true", help="Create an agent-owned bridge worktree without launching it")
    p.add_argument("--caller-worktree", default=None, help="With --bridge: retain the caller's navigation identity")
    kinds.add_argument(
        "--system",
        action="store_true",
        help="Create a daemon-owned worktree (hidden from Picker, "
        "cleanup-exempt; tear down with remove-system)",
    )
    p.add_argument(
        "--name",
        default=None,
        help="With --system: short slug for the worktree id (e.g. the service name)",
    )
    p.add_argument(
        "--owner",
        default=None,
        help="With --system: owning service name (recorded for the browse view)",
    )
    p.add_argument(
        "--interface",
        default=None,
        choices=["cli", "acp"],
        help="Stamp the worktree's interface mark (cli|acp). Default: "
        "derived from kind (bridge=acp, else cli). See #2668.",
    )
    p.add_argument(
        "--origin",
        default=None,
        choices=["user", "system", "delegate"],
        help="Stamp who kicked the work off (user|system|delegate). "
        "user = operator (NF/Picker), delegate = agent-spawned, "
        "system = background/daemon. Default: derived from kind + "
        "caller. Governs Picker/cockpit visibility. See #2668.",
    )
    p.add_argument(
        "--dispatch-task-id", default=None, help="Task id for a dispatch-created attempt worktree"
    )
    p.add_argument(
        "--dispatch-reservation-key",
        default=None,
        help="Exact spawn reservation that created this worktree",
    )
    p.add_argument(
        "--dispatch-attempt",
        type=int,
        default=None,
        help="Positive dispatch spawn-attempt ordinal",
    )
    p.add_argument(
        "--dispatch-driver",
        default=None,
        help="Dispatch lifecycle driver that owns this allocation",
    )
    p.add_argument(
        "--dispatch-supervisor",
        default=None,
        help="Exact supervisor process provenance for this allocation",
    )
    p.add_argument(
        "--dispatch-cohort", default=None,
        help="Original assignment cohort JSON; requires complete dispatch allocation provenance",
    )
    p.add_argument(
        "--owner-ref",
        default=None,
        dest="owner_ref",
        help="Qualified ref (machine/project/worktree_id[#session]) of "
        "the worktree that owns this one as an outbound resource. "
        "Defaults to the calling worktree resolved from CWD; "
        "pass explicitly when the command runs from another directory.",
    )
    p.add_argument(
        "--no-owner",
        action="store_true",
        dest="no_owner",
        help="Create a deliberately top-level worktree: do NOT inherit "
        "an owner from the CWD, or a "
        "parent session from COPILOT_AGENT_SESSION_ID, so no parent's "
        "finalize or terminal-cleanup gate is held on it (Ph6).",
    )
    p.add_argument(
        "--agent",
        default=None,
        dest="bound_agent",
        help="Bind a charter (agent-bridge spawn profile name, e.g. "
        "board-sweep-worker) to this worktree: agent-bridge reads the "
        "binding when spawning/resuming any session here instead of "
        "the venue's bare default. A charter is a spawn profile, never "
        "its own first-class agent-bridge target.",
    )
    from . import sparse_checkout
    sparse_checkout.add_sparse_args(p)
    p.add_argument(
        "--no-pair",
        action="store_true",
        dest="no_pair",
        help="Skip the paired-knowledge carve for THIS creation only, "
        "regardless of --origin -- for a registrar/pool declaration with "
        "no bound knowledge repo to give its workers. Narrower than the "
        "whole-host AGENT_WORKTREES_NO_PAIR env var, which still applies "
        "on top of this flag.",
    )
    p.add_argument(
        "--seed",
        default=None,
        help="An optional prompt queued as the session's first "
        "interactive turn once Copilot is actually ready, "
        "fire-and-forget past the auto-update/bootstrap flow. "
        "Persisted on the new record (this command never launches "
        "Copilot itself, so it can only be stored here); delivered "
        "and cleared by `agent-worktrees embody`/`copilot` on the "
        "first attach -- an arbitrary direct tmux/psmux attach, or a "
        "launch that bypasses embody, will not deliver it.",
    )
    session_model_state.add_model_args(p)
    p.add_argument("--reconcile-pending", action="store_true", help="Inspect/reconcile an interrupted --creation-key without creating a replacement")
    p.add_argument("--capabilities", action="store_true", help="Report create CLI contract capabilities as JSON without allocating")
    p.add_argument("--json", action="store_true", help="JSON output mode (stdout is JSON only)")

    p = sub.add_parser(
        "run",
        help="Run an inner (possibly cross-repo) subcommand and journal the "
        "resource it produces as an outbound claim on THIS worktree "
        '(e.g. run "<other-project> create --json")',
    )
    p.add_argument(
        "--owner-ref",
        default=None,
        dest="owner_ref",
        help="Override the auto-resolved owner ref "
        "(machine/project/worktree_id[#session]) for the calling "
        "worktree. Default: resolved from the current directory.",
    )
    p.add_argument(
        "inner_command",
        nargs=argparse.REMAINDER,
        help="The inner subcommand to run, as a quoted string or "
        'trailing tokens (e.g. "copilot-extensions create --json")',
    )

    p = sub.add_parser("remove-system", help="Remove a system worktree by id")
    p.add_argument("worktree_id", help="Worktree id to remove")
    p.add_argument("--force", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--json", action="store_true", help="JSON output mode (stdout is JSON only)")

    p = sub.add_parser("sync", help="Fast-forward worktrees to the default branch", allow_abbrev=False)
    p.add_argument("--stream", action="store_true", help="Stream D4 progress and full results (requires --json)")
    p.add_argument(
        "--paired", action="store_true",
        help="Sync both registered worktree members before preparing local plugins",
    )
    p.add_argument("--require-verified-sync", action="store_true", help="Require verified fetch, branch identity, and plugin preparation before Git mutation")
    p.add_argument(
        "--worktree-id",
        default=None,
        help="Sync a single worktree by ID (default: all active worktrees on this machine)",
    )
    p.add_argument(
        "--all",
        action="store_true",
        help="Sync every active worktree (the default when no --worktree-id is given)",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help='Emit JSON results (a single object with --worktree-id, else {"results": [...]})',
    )


def _slugify(text: str) -> str:
    """Lowercase, keep alnum/dash, collapse the rest to single dashes."""
    import re

    s = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    return s or "daemon"


def cmd_move(args: argparse.Namespace) -> int:
    from . import checkout_relocation
    from yaml import YAMLError

    if args.capabilities:
        if args.worktree_id or args.destination or args.apply or args.abort or args.check_live:
            output.err("move capability discovery accepts no target or effects")
            return 1
        print(json.dumps(checkout_relocation.capabilities()))
        return 0
    try:
        if not args.worktree_id or not args.destination:
            raise ValueError("move requires an exact worktree ID and --to destination")
        config = cfg.load_config()
        operation = (
            checkout_relocation.abort if args.abort
            else checkout_relocation.move if args.apply else checkout_relocation.plan
        )
        if args.check_live:
            from .checkout_relocation_plan import check_live

            operation = check_live
        result = operation(args.worktree_id, args.destination, config)
        print(json.dumps(result, sort_keys=True))
        return 0
    except (
        ValueError, OSError, RuntimeError, git_ops.GitError, YAMLError, subprocess.TimeoutExpired,
        execution_spaces.ExecutionSpaceError,
    ) as exc:
        print(json.dumps({"schema": checkout_relocation.SCHEMA, "error": str(exc), "complete": False}))
        return 1


def cmd_remove_system(args: argparse.Namespace) -> int:
    """Remove a system worktree by id (git worktree + tracking record)."""
    config = cfg.load_config()
    tracking_path = cfg.tracking_dir()
    wt_id = getattr(args, "worktree_id", None)
    force = getattr(args, "force", False)
    if not wt_id:
        output.err("remove-system requires a worktree id")
        return 2

    yaml_path = tracking_path / f"{wt_id}.yaml"
    if not yaml_path.exists():
        output.err(f"no such worktree: {wt_id}")
        return 1

    def _fail(message: str) -> int:
        if getattr(args, "json", False):
            return output._json_error(message)
        output.err(message)
        return 1

    from . import empty_record_removal

    if empty_record_removal.is_empty(yaml_path):
        removed, message = empty_record_removal.remove(wt_id, yaml_path, config)
        if not removed:
            return _fail(message)
        activity.log_event("system_worktree_removed", worktree_id=wt_id, empty_record=True)
        if getattr(args, "json", False):
            output._json_output({"removed": wt_id, "empty_record": True, "note": message})
        else:
            print(f"✅ {message}")
        return 0
    rec = tracking.load_record(yaml_path)
    if rec.kind not in tracking.MANAGED_KINDS:
        output.err(
            f"{wt_id} is not a managed (system/bridge) worktree (kind={rec.kind}); refusing"
        )
        return 1

    outcome = cast(Callable[..., remove_guard.GuardedRemoval], remove_guard.perform)(
        wt_id,
        yaml_path,
        config,
        force=force,
        remove_fn=_remove_managed_worktree,
        tracking_path=tracking_path,
    )
    if not outcome.ok:
        return _fail(outcome.message)
    if not outcome.removed:
        rec = cast(tracking.WorktreeRecord, outcome.rec)
        loc = f"; worktree path: {rec.worktree_path}" if rec.worktree_path else ""
        return _fail(
            f"failed to fully remove system worktree {wt_id}: "
            f"{'; '.join(outcome.warnings) or 'removal failed'}{loc}; "
            "tracking record retained for retry"
        )
    activity.log_event("system_worktree_removed", worktree_id=wt_id)
    if getattr(args, "json", False):
        output._json_output({"removed": wt_id})
    else:
        print(f"✅ Removed system worktree: {wt_id}")
    return 0


def cmd_create(args: argparse.Namespace) -> int:
    """Create a new worktree non-interactively."""
    from .create_destination import creation_kind

    try:
        if (cap := validate_create_cli_args(args)) is not None:
            print(json.dumps(cap, sort_keys=True))
            return 0
    except CreationRequestFailure as exc:
        if args.json:
            output._json_output(exc.payload())
        else:
            output.err(str(exc))
        return 1
    except ValueError as exc:
        output.err(str(exc))
        return 1

    is_system = getattr(args, "system", False)
    no_owner = getattr(args, "no_owner", False)
    owner_ref = (
        None
        if (is_system or no_owner)
        else getattr(args, "owner_ref", None)
    )
    dispatch_fields: dict[str, Any] = {
        "task_id": getattr(args, "dispatch_task_id", None),
        "reservation_key": getattr(args, "dispatch_reservation_key", None),
        "attempt": getattr(args, "dispatch_attempt", None),
        "driver": getattr(args, "dispatch_driver", None),
        "supervisor": getattr(args, "dispatch_supervisor", None),
    }
    present_dispatch_fields: set[str] = {key for key, value in dispatch_fields.items() if value is not None}
    if present_dispatch_fields and len(present_dispatch_fields) != len(dispatch_fields):
        missing = sorted(set(dispatch_fields) - present_dispatch_fields)
        message = "dispatch allocation provenance requires all fields; missing " + ", ".join(
            missing
        )
        if args.json:
            return output._json_error(message)
        output.err(message)
        return 1
    if present_dispatch_fields:
        attempt = dispatch_fields["attempt"]
        if (
            not isinstance(attempt, int) or isinstance(attempt, bool)
            or not 1 <= attempt <= tracking.MAX_PERSISTED_COUNTER
        ):
            message = f"dispatch attempt must be an integer between 1 and {tracking.MAX_PERSISTED_COUNTER}"
            if args.json:
                return output._json_error(message)
            output.err(message)
            return 1
        invalid = [
            key
            for key in ("task_id", "reservation_key", "driver", "supervisor")
            if not isinstance(dispatch_fields[key], str)
            or not dispatch_fields[key].strip()
            or len(dispatch_fields[key].strip()) > tracking.DISPATCH_PROVENANCE_TEXT_MAX
        ]
        if invalid:
            message = (
                "dispatch allocation fields must be non-empty and at most "
                f"{tracking.DISPATCH_PROVENANCE_TEXT_MAX} characters: {', '.join(invalid)}"
            )
            if args.json:
                return output._json_error(message)
            output.err(message)
            return 1
        for key in ("task_id", "reservation_key", "driver", "supervisor"):
            value = dispatch_fields[key]
            if isinstance(value, str):
                dispatch_fields[key] = value.strip()
    dispatch_attempt = dispatch_fields if present_dispatch_fields else None
    raw_cohort = getattr(args, "dispatch_cohort", None)
    if raw_cohort is not None:
        from .dispatch_cohort import parse_json

        try:
            if dispatch_attempt is None:
                raise ValueError("dispatch cohort requires complete dispatch allocation provenance")
            dispatch_attempt["cohort"] = parse_json(
                raw_cohort, task_id=dispatch_attempt["task_id"],
                reservation_key=dispatch_attempt["reservation_key"],
            ).to_dict()
        except ValueError as exc:
            if args.json:
                return output._json_error(str(exc))
            output.err(str(exc))
            return 1
    with output.stdout_to_stderr():
        try:
            kind = creation_kind(args)
            if project_state.namespaced():
                project_state.ensure_project_state(cfg.project_name())
            config = cfg.load_config()
            if any(getattr(args, field, None) is not None for field in ("machine", "repo", "creation_request_id")):
                from . import create_destination

                result = create_destination.create(
                    args, owner_ref=owner_ref, dispatch_attempt=dispatch_attempt,
                    invocation_cwd=_core()._INVOCATION_CWD or Path.cwd(),
                    create_local=_create_worktree_core,
                )
            else:
                if not owner_ref and not (is_system or no_owner):
                    owner_ref = _resolve_owner_ref()
                result = _create_worktree_core(
                    config,
                    no_mux=True,
                    kind=kind,
                    owner=(getattr(args, "owner", None) or getattr(args, "name", None))
                    if is_system
                    else None,
                    name=getattr(args, "name", None) if is_system else None,
                    interface=getattr(args, "interface", None),
                    origin=getattr(args, "origin", None),
                    caller_worktree=getattr(args, "caller_worktree", None),
                    owner_ref=owner_ref,
                    inherit_parent_session=not (is_system or no_owner),
                    dispatch_attempt=dispatch_attempt,
                    bound_agent=getattr(args, "bound_agent", None),
                    sparse_paths=getattr(args, "sparse_paths", None),
                    sparse_mode=getattr(args, "sparse_mode", None),
                    no_pair=getattr(args, "no_pair", False),
                    pending_seed=getattr(args, "seed", None),
                    **({"copilot_args": _seed_args} if (_seed_args := session_model_state.cli_args_from_namespace(args)) else {}),
                    creation_key=getattr(args, "creation_key", None), reconcile_pending=bool(getattr(args, "reconcile_pending", False)),
                    build_launch_plan=False,
                    identity_mode="tuple-v1",
                )
        except CreationRequestFailure as exc:
            if args.json:
                output._json_output(exc.payload())
            else:
                output.err(str(exc))
            return 3 if exc.status == "pending" else 1
        except LaunchSeedStagingFailure as exc:
            return exc.emit(json_out=args.json)
        except claims_cli.CoordinationReadinessFailure as exc:
            return claims_cli._emit_coordination_rejection(exc.readiness, json_out=args.json)
        except Exception as e:
            if args.json:
                return output._json_error(str(e))
            output.err(str(e))
            return 1

    if args.json:
        output._json_output(result)
        return 0

    wt = result["worktree"]
    label = "system worktree" if is_system else "worktree"
    print(f"✅ Created {label}: {wt['id']}")
    print(f"   Path:   {wt['path']}")
    print(f"   Branch: {wt['branch']}")
    if "allocation" in result:
        print(f"   Origin linkage: {result['allocation']['linkage']}")
        if result["allocation"]["creation_key"] is not None:
            print(f"   Retry creation key: {result['allocation']['creation_key']!r}")
        print(f"   Recovery request ID: {result['allocation']['request_id']}")
    return 0


def _resolve_owner_ref() -> str | None:
    """Build this worktree's qualified owner ref from the current context."""
    from . import create_destination

    cwd = _core()._INVOCATION_CWD or Path.cwd()
    cwd_project = create_destination._cwd_project(cwd)
    if cwd_project and cwd_project != cfg.project_name():
        return create_destination._origin(cwd, None, standalone=False)[2]
    try:
        config = cfg.load_config()
    except Exception:
        return None
    caller_id = _infer_worktree_id_from_cwd(config)
    if not caller_id:
        from .ownership_stitcher import resolve_session_owner_ref
        return _resolve_anchor_owner_ref(config, cwd=cwd) or resolve_session_owner_ref(
            os.environ.get("COPILOT_AGENT_SESSION_ID") or None, invocation_cwd=cwd,
        )
    try:
        project = cfg.project_name()
    except Exception:
        project = config.repo_name
    session = os.environ.get("COPILOT_AGENT_SESSION_ID") or None
    machine = worktree_identity.reference_machine(config, caller_id, project=project)
    return claim_api.format_claim_ref(machine, project, caller_id, session)


def _resolve_anchor_owner_ref(
    config: cfg.Config, *, cwd: Path | None = None, project: str | None = None,
) -> str | None:
    """Resolve an ANCHOR owner ref when the CWD is a **singleton** repo's anchor."""
    try:
        from . import repos as _repos

        project = project or cfg.project_name()
    except Exception:
        return None
    if not project:
        return None
    try:
        entry = _repos.find_repo(project)
    except Exception:
        return None
    if entry is None or entry.repo_class != "singleton":
        return None
    anchor = entry.local_path()
    if not anchor:
        return None
    try:
        cwd = (cwd or Path.cwd()).resolve()
        anchor_p = Path(anchor).resolve()
        if cwd != anchor_p and anchor_p not in cwd.parents:
            return None
    except Exception:
        return None
    session = os.environ.get("COPILOT_AGENT_SESSION_ID") or None
    machine = worktree_identity.reference_machine(config, claim_api.ANCHOR_ID, project=project)
    return claim_api.format_anchor_ref(machine, project, session)


def _claim_from_run_output(stdout: str) -> claim_api.ResourceClaim | None:
    """Recognize the resource an inner command produced from its JSON output."""
    from .worktree_machine_identity import WorktreeMachineIdentityError, execution_machine_from_fields

    try:
        data = json.loads(stdout)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    wt = data.get("worktree")
    if not isinstance(wt, dict):
        wt = data if data.get("id") and (
            data.get("machine") or "machine_identity_version" in data
        ) else None
    if isinstance(wt, dict):
        wid = wt.get("id")
        try:
            machine = execution_machine_from_fields(wt)
        except WorktreeMachineIdentityError as error:
            output.err(f"run: invalid worktree identity; pending ownership is retained: {error}")
            return None
        project = wt.get("repo")
        if wid and machine:
            ref = claim_api.format_claim_ref(
                str(machine), str(project) if project else None, str(wid)
            )
            return claim_api.ResourceClaim(
                kind="worktree",
                ref=ref,
                created_at=tracking._now_iso(),
                state="active",
            )
    pr = data.get("pr")
    if isinstance(pr, dict) and pr.get("ref"):
        return claim_api.ResourceClaim(
            kind="pr",
            ref=str(pr["ref"]),
            created_at=tracking._now_iso(),
            state="active",
        )
    return None


def _ensure_anchor_ledger(
    parsed: claim_api.ClaimRef,
    tracking_dir: Path,
) -> tracking.WorktreeRecord | None:
    """Lazily materialize a singleton project's ``@anchor`` claim ledger."""
    from types import SimpleNamespace

    from . import execution_spaces, repos as _repos

    project = parsed.project or cfg.project_name()
    if not project:
        raise execution_spaces.ExecutionSpaceError("anchor requires a receiving project")
    config = execution_spaces.project_record_config(SimpleNamespace(repo=project))
    anchor = config.default_repo.anchor
    entry = _repos.find_repo(project)
    registered_anchor = entry.local_path() if entry else None
    if registered_anchor and Path(registered_anchor).resolve() != Path(anchor).resolve():
        raise execution_spaces.ExecutionSpaceError(
            "registered anchor conflicts with the receiving project configuration",
        )
    if parsed.machine and not execution_spaces.require_owner_identity(parsed.machine, config):
        raise execution_spaces.ExecutionSpaceError(
            "anchor owner belongs to a different execution space",
        )
    return claim_api.load_or_create_anchor_record(
        anchor, project, config.machine, config.platform, tracking_dir,
        identity_mode="tuple-v1", config=config,
    )


def _journal_run_claim(owner_ref: str, stdout: str) -> claim_api.ResourceClaim | None:
    """Append the produced-resource claim to the caller's tracking record."""
    parsed = claim_api.parse_claim_ref(owner_ref)
    if parsed is None:
        return None
    tdir = (
        cfg.tracking_dir(parsed.project)
        if parsed.is_anchor and parsed.project else cfg.tracking_dir()
    )
    rec_path = tdir / f"{parsed.worktree_id}.yaml"
    if not rec_path.exists():
        if parsed.is_anchor:
            record = _ensure_anchor_ledger(parsed, tdir)
            if record is None:
                return None
        else:
            return None
    with tracking._RecordLock(rec_path, require_sidecar=True):
        record = tracking.load_record(rec_path)
        from .execution_spaces import require_project_record_mutation

        require_project_record_mutation(record)
        from .allocation_run import existing_claim

        protected = existing_claim(record, stdout)
        if protected is not None:
            return protected
        claim = _claim_from_run_output(stdout)
        if claim is None:
            return None
        # Idempotency contract matches `pr_ops._ensure_pr_claim`: capture
        # whether this ref is already an active `pr` claim BEFORE mutating
        # -- `add_resource_claim` reuses a matching ref rather than
        # duplicating it, so a repeat `run` observing the same already-
        # claimed PR must never feed a spurious second "claimed" event.
        already_active = claim.kind == "pr" and any(
            c.ref == claim.ref and c.kind == "pr" and c.state == obligations.ACTIVE
            for c in record.resources
        )
        claim_api.add_resource_claim(record, claim, save=False)
        tracking.save_record(record, rec_path)
    if claim.kind == "pr" and not already_active:
        # worktree-claims-transitive-finalization Phase 3b: feed this
        # mutation into the same append-only ownership ledger `pr_ops.py`
        # and the daemon claim verbs already feed, after the save above
        # is durably confirmed (never before).
        claim_history.record_pr_event(
            claim.ref, worktree_id=record.worktree_id, machine=record.execution_machine,
            event="claimed", project=record.repo,
        )
    return claim


def cmd_run(args: argparse.Namespace) -> int:
    """Run an inner subcommand and journal the resource it produces as an outbound claim."""
    raw = list(getattr(args, "inner_command", None) or [])
    if not raw:
        output.err('run: no subcommand given. Usage: run "<subcommand ...>"')
        return 2
    cmd_str = raw[0] if len(raw) == 1 else " ".join(raw)

    owner_ref = getattr(args, "owner_ref", None) or _core_helper("_resolve_owner_ref", _resolve_owner_ref)()
    if not owner_ref:
        output.err(
            "run: could not resolve the calling worktree from the current "
            "directory. Refusing to create a resource without creator "
            "ownership; run from a managed worktree or pass --owner-ref."
        )
        return 1

    try:
        run_config = cfg.load_config()
        parsed_owner = claim_api.parse_claim_ref(owner_ref)
        if parsed_owner is not None and parsed_owner.is_qualified:
            if parsed_owner.project != run_config.repo_name:
                run_config = cfg.load_project_config(cast(str, parsed_owner.project))
    except (OSError, RuntimeError, ValueError) as exc:
        output.err(f"run: cannot resolve owner: {exc}")
        return 1
    if parsed_owner is None or not parsed_owner.is_qualified:
        output.err(
            "run: --owner-ref must be a qualified "
            f"machine/project/worktree_id ref (got {owner_ref!r})"
        )
        return 1
    from .execution_spaces import ExecutionSpaceError, require_owner_identity

    try:
        local_owner = (
            parsed_owner.machine == run_config.machine
            or require_owner_identity(cast(str, parsed_owner.machine), run_config)
        )
    except ExecutionSpaceError as exc:
        output.err(f"run: cannot resolve owner execution space: {exc}")
        return 1
    if not local_owner:
        output.err(
            f"run: cross-machine owner {owner_ref} cannot synchronously reserve "
            "this resource; use a dispatch/lease flow that persists remote "
            "ownership before creation"
        )
        return 1
    readiness = claims_cli._coordination_readiness_for_owner_ref(owner_ref, run_config)
    if not readiness.ready:
        output.err(f"run: {readiness.code}: {readiness.error}")
        return 3

    owner_path = None
    pending_ref = ""
    if owner_ref:
        try:
            owner_path, _owner_id, owner_err = claims_cli._resolve_owner_ref_record_path(
                owner_ref, run_config
            )
            if owner_err:
                raise RuntimeError(owner_err)
            if owner_path is not None and not owner_path.exists():
                if parsed_owner and parsed_owner.is_anchor:
                    _ensure_anchor_ledger(parsed_owner, owner_path.parent)
            if owner_path is not None and not owner_path.exists():
                raise RuntimeError(f"same-machine owner ledger is missing: {owner_ref}")
            if owner_path is not None:
                pending_ref = f"pending-run:{secrets.token_hex(12)}"
                with tracking._RecordLock(owner_path, require_sidecar=True):
                    owner_record = tracking.load_record(owner_path)
                    from .execution_spaces import require_project_record_mutation

                    require_project_record_mutation(owner_record)
                    claim_api.add_resource_claim(
                        owner_record,
                        claim_api.ResourceClaim(
                            kind="workdir",
                            ref=pending_ref,
                            created_at=tracking._now_iso(),
                            state=obligations.ACTIVE,
                            note=f"pending resource creation: {cmd_str[:160]}",
                        ),
                        save=False,
                    )
                    tracking.save_record(owner_record, owner_path)
        except Exception as exc:
            output.err(f"run: cannot freeze owner ledger before creation: {exc}")
            return 1

    reused_allocation = False
    claim = None

    def _finish_pending() -> bool:
        nonlocal reused_allocation, claim

        if owner_path is None or not pending_ref:
            claim = _claim_from_run_output(child_stdout) if child_stdout.strip() else None
            return claim is not None
        try:
            with tracking._RecordLock(owner_path, require_sidecar=True):
                owner_record = tracking.load_record(owner_path)
                from .execution_spaces import require_project_record_mutation

                require_project_record_mutation(owner_record)
                from .allocation_run import existing_claim

                protected = existing_claim(owner_record, child_stdout)
                if protected is None and child_stdout.strip():
                    claim = _claim_from_run_output(child_stdout)
                if claim is None and protected is None:
                    return False
                owner_record.resources = [
                    item for item in owner_record.resources if item.ref != pending_ref
                ]
                # Idempotency contract matches `pr_ops._ensure_pr_claim`:
                # capture whether this ref is already an active `pr` claim
                # BEFORE mutating -- a repeat `run` observing the same
                # already-claimed PR must never feed a spurious second
                # "claimed" event.
                already_active = claim is not None and claim.kind == "pr" and any(
                    item.ref == claim.ref and item.kind == "pr"
                    and item.state == obligations.ACTIVE
                    for item in owner_record.resources
                )
                if protected is None and claim is not None:
                    claim_api.add_resource_claim(owner_record, claim, save=False)
                tracking.save_record(owner_record, owner_path)
                reused_allocation = protected is not None
            if claim is not None and claim.kind == "pr" and not already_active:
                # worktree-claims-transitive-finalization Phase 3b: this is
                # the actual live save site for `run`'s produced PR claim
                # (the pending-ref placeholder above is replaced with the
                # real claim here) -- feed it into the same append-only
                # ownership ledger `pr_ops.py` and the daemon claim verbs
                # already feed, only after the save above is durably
                # confirmed.
                claim_history.record_pr_event(
                    claim.ref, worktree_id=owner_record.worktree_id,
                    machine=owner_record.execution_machine, event="claimed",
                    project=owner_record.repo,
                )
            return True
        except Exception as exc:
            output.err(f"run: could not settle pending ownership: {exc}")
            return False

    try:
        proc = subprocess.run(
            cmd_str,
            shell=True,
            stdout=subprocess.PIPE,
            text=True,
        )
    except Exception as e:
        output.err(
            f"run: failed to execute inner command: {e}; pending ownership "
            f"{pending_ref or '(cross-machine)'} is retained"
        )
        return 1
    child_stdout = proc.stdout or ""
    sys.stdout.write(child_stdout)
    sys.stdout.flush()

    if not _finish_pending():
        if claim is None:
            output.err(
                f"run: resource command exited {proc.returncode} but no claim could "
                f"be parsed; pending ownership {pending_ref or '(cross-machine)'} is retained"
            )
        return proc.returncode or 1
    if reused_allocation:
        output.err("run: retained original protected allocation responsibility; linkage reconciles asynchronously")
    elif claim is not None:
        output.err(f"run: journaled outbound claim {claim.ref} ({claim.kind}) on {owner_ref}")
    return proc.returncode


def _sync_one_record(
    rec: tracking.WorktreeRecord,
    repo: cfg.RepoConfig,
    active_paths: set[str],
) -> dict[str, Any]:
    """Fast-forward one worktree (FF-only, never an active session)."""
    if not (rec.worktree_path and Path(rec.worktree_path).exists()):
        return {"worktree_id": rec.worktree_id, "updated": False, "reason": "gone", "behind": 0}
    info = git_ops.classify_worktree(
        rec.worktree_path,
        rec.branch,
        fetch=False,
        remote=repo.remote,
        default_branch=repo.default_branch,
        active_paths=active_paths,
    )
    info = worktree_git_facts.apply_tracking_override(rec, info)
    if info.state == git_ops.WorktreeState.ACTIVE:
        return {
            "worktree_id": rec.worktree_id,
            "updated": False,
            "reason": "active",
            "behind": info.behind,
        }
    ff = git_ops.fast_forward_worktree(
        rec.worktree_path,
        remote=repo.remote,
        default_branch=repo.default_branch,
        do_fetch=False,
    )
    return {
        "worktree_id": rec.worktree_id,
        "updated": ff.updated,
        "reason": ff.reason,
        "behind": ff.behind,
    }


def sync_one(wt_id: str) -> dict[str, Any]:
    """Fast-forward a single worktree by ID; return a JSON-ready result dict."""
    config = cfg.load_config()
    repo = config.default_repo
    tracking_path = cfg.tracking_dir()
    wt_id = worktree_identity._resolve_worktree_id(wt_id)
    yaml_path = tracking_path / f"{wt_id}.yaml"
    if not yaml_path.exists():
        return {"worktree_id": wt_id, "updated": False, "reason": "not-found", "behind": 0}
    rec = tracking.load_record(yaml_path)
    if git_ops.has_remote(repo.remote, cwd=repo.anchor):
        try:
            git_ops.fetch(repo.remote, cwd=repo.anchor)
        except Exception:
            pass
    session_ctx = sessions.scan_sessions_fast([rec])
    active_paths = _build_active_paths([rec], session_ctx, copilot_only=False)
    return cast(dict[str, Any], _core_helper("_sync_one_record", _sync_one_record)(rec, repo, active_paths))


def finalize_one(wt_id: str) -> dict[str, Any]:
    """Finalize a single worktree by ID; return a JSON-ready result dict."""
    import contextlib
    import io

    try:
        config = cfg.load_config()
    except Exception as e:
        return {
            "worktree_id": wt_id,
            "success": False,
            "ok": False,
            "reason": str(e) or "config load failed",
        }
    wt_id = worktree_identity._resolve_worktree_id(wt_id)
    sink = io.StringIO()
    try:
        with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            success = fin.validate_and_finalize(wt_id, config)
    except Exception as e:
        return {
            "worktree_id": wt_id,
            "success": False,
            "ok": False,
            "reason": (str(e) or type(e).__name__),
        }
    status = "finalized"
    try:
        yaml_path = cfg.tracking_dir() / f"{wt_id}.yaml"
        if yaml_path.exists():
            status = tracking.load_record(yaml_path).status
    except Exception:
        pass
    return {"worktree_id": wt_id, "success": bool(success), "ok": bool(success), "status": status}


def cmd_sync(args: argparse.Namespace) -> int:
    """Fast-forward worktrees to their upstream default branch (FF-only)."""
    from .worktree_sync import cmd_sync as synchronize

    return synchronize(args)
