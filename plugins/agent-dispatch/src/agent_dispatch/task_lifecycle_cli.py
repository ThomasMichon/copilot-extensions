"""Task lifecycle and admin command bodies extracted from ``__main__.py``."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from types import ModuleType
from typing import Any, cast

from worktree_identity import WorktreeMachineIdentityError, parse_machine_identity

from .loop_commands import _resolve_cli_module
from .task_recovery_cli import _cmd_reset as _cmd_reset  # compatibility export


class _LifecycleCLI(ModuleType):
    _emit: Callable[[object], int]


def _core() -> _LifecycleCLI:
    return cast(_LifecycleCLI, _resolve_cli_module())


def _cmd_claim(args: argparse.Namespace) -> int:
    # The positional is the TASK id (consistent with start/complete/yield/abandon,
    # which all take the task id first); ``--task`` is kept as a back-compat alias.
    # The owner/worker id -- rarely needed, since identity resolves from CWD -- is
    # the explicit ``--worker``/``--as`` flag. This removes the old ambiguity where
    # a bare ``claim <id>`` bound <id> to the worker slot and silently leased an
    # arbitrary task under it.
    task_id = args.task_id or args.task
    if args.task_id and args.task and args.task_id != args.task:
        print(
            f"agent-dispatch claim: conflicting task ids (positional '{args.task_id}' "
            f"vs --task '{args.task}'). Pass the task id once.",
            file=sys.stderr,
        )
        return 2
    machine, worktree = _core()._identity(args)
    all_repos = bool(getattr(args, "all_repos", False))
    repo = None if all_repos else _core()._scope_repo(args)
    if not all_repos and not repo:
        print(_core()._REPO_UNRESOLVED, file=sys.stderr)
        return 2
    with _core()._client(args) as c:
        task = c.claim(
            worker_id=args.worker_id,
            capabilities=args.capability or [],
            repo=repo,
            all_repos=all_repos,
            machine=machine,
            worktree=worktree,
            task_id=task_id,
            lease_seconds=args.lease_seconds,
            evaluation=getattr(args, "evaluation", False),
        )
    if task is None:
        print("no claimable task", file=sys.stderr)
        return 3
    from .client_authority import qualify_task

    return _core()._emit(_core()._enrich(qualify_task(args, task)))

def _cmd_worktree_status(args: argparse.Namespace) -> int:
    machine, worktree = _core()._identity(args)
    if not machine or not worktree:
        print(
            "agent-dispatch: could not resolve worktree identity — pass --machine and --worktree "
            "(agent-worktrees not found, or not inside a worktree)",
            file=sys.stderr,
        )
        return 2
    repo = _core()._scope_repo(args)
    if not repo:
        print(_core()._REPO_UNRESOLVED, file=sys.stderr)
        return 2
    with _core()._client(args) as c:
        inbox = c.mine(machine, worktree, repo=repo)
    return _core()._emit(_core()._enrich({"machine": machine, "worktree": worktree, "repo": repo, **inbox}))

def _cmd_claim_status(args: argparse.Namespace) -> int:
    """Claim-provider callback (claim-provider-pattern effort): ``claim-status
    <task_id>`` for the task namespaces agent-worktrees'
    claim-provider registry resolves. Returns the small envelope
    ``agent_worktrees.claim_providers`` documents -- ``exists`` (required),
    plus ``state``/``detail`` when the task is known. ``exists: False`` is
    reserved for a confirmed 404 (no such task) -- any other coordinator
    failure (auth, 5xx, unreachable) exits non-zero with a stderr message
    instead, so the registry's own caller degrades to
    ``{"available": false, ...}`` rather than treating an outage as a
    confirmed absence.
    Explicit local/central namespaces carry their fixed target flags; an
    ambiguous legacy reference fails unavailable after explicit mode is enabled.

    Passes ``ensure=False`` to ``_client`` -- the default ``ensure=True``
    can spend up to ``_ensure_local_coordinator``'s own lazy-startup wait
    (~20s) before ever issuing the actual request, which alone exceeds the
    registry's 15s status-callback budget even on an ordinary cold-start,
    not just an error case. A cold/absent local coordinator is exactly the
    kind of "provider not currently available" this callback should report
    quickly, not spend most of its budget trying to boot.
    """
    from .client import DispatchError
    from .client_authority import client_authority, require_explicit_claim_authority

    require_explicit_claim_authority(args)
    waiter_generation = getattr(args, "waiter_generation", None)
    restart_policy = bool(getattr(args, "native_restart_policy", False))
    if waiter_generation is not None:
        from . import waiter_claim_status
        from .config import shared_url

        if restart_policy or args.task_id.startswith("l1."):
            print(
                "agent-dispatch: --waiter-generation cannot combine with --native-restart-policy or relationship refs",
                file=sys.stderr,
            )
            return 1
        try:
            task_id, generation = waiter_claim_status.validate_subject(args.task_id, waiter_generation)
        except ValueError as exc:
            print(f"agent-dispatch: {exc}", file=sys.stderr)
            return 1
        authority = client_authority(args)
        if authority == "legacy":
            print(
                "agent-dispatch: --waiter-generation requires an explicit task authority (--local, --shared, or --url)",
                file=sys.stderr,
            )
            return 1
        if authority == "central" and not shared_url():
            snap = waiter_claim_status.unconfigured_snapshot(task_id, generation, authority="central")
            return _core()._emit({"exists": False, "waiter_claim_status": snap})
        if authority == "local" and waiter_claim_status.local_authority_positively_unconfigured():
            snap = waiter_claim_status.unconfigured_snapshot(task_id, generation, authority="local")
            return _core()._emit({"exists": False, "waiter_claim_status": snap})
        try:
            with _core()._client(args, ensure=False, allow_ssh_failover=False) as c:
                payload = c.waiter_claim_status(task_id, generation)
        except DispatchError as exc:
            print(
                f"agent-dispatch: waiter claim status error HTTP {exc.status_code}: {exc.detail}",
                file=sys.stderr,
            )
            return 1
        except Exception as exc:
            print(f"agent-dispatch: coordinator unreachable: {exc}", file=sys.stderr)
            return 1
        status_obj = payload.get("waiter_claim_status") if isinstance(payload, dict) else None
        if not waiter_claim_status.valid_snapshot(status_obj, task_id=task_id, generation=generation):
            print(
                "agent-dispatch: coordinator does not confirm waiter generation claim status",
                file=sys.stderr,
            )
            return 1
        assert isinstance(status_obj, dict)
        return _core()._emit({
            "exists": bool(status_obj["task_exists"]),
            "waiter_claim_status": {**status_obj, "authority": authority},
        })
    if args.task_id.startswith("l1."):
        from .task_relationship_cli import claim_status

        return claim_status(args, core=_core())
    if restart_policy and not any(
        getattr(args, flag, None) for flag in ("local", "shared", "url")
    ):
        raise DispatchError(409, "native restart policy requires an explicit task authority")
    options = {"ensure": False}
    if restart_policy:
        options.update(allow_ssh_failover=False, read_only=True)
    try:
        with _core()._client(args, **options) as c:
            task = (
                c.get(args.task_id, native_restart_policy=True) if restart_policy else c.get(args.task_id)
            )
            if restart_policy:
                policy = task.get("native_restart_policy") if isinstance(task, dict) else None
                if (
                    not isinstance(policy, dict) or policy.get("schema") != "native-restart-task-policy"
                    or type(policy.get("version")) is not int or policy["version"] != 1
                    or policy.get("task_id") != args.task_id
                    or type(policy.get("task_qualified")) is not bool
                    or policy["task_qualified"] and policy.get("pending_steer") is not False
                    or policy.get("launch_authorized") is not False
                    or policy.get("automatic_eligible") is not False
                ):
                    raise DispatchError(502, "coordinator does not confirm native restart policy")
            elif "task_obligation" in task:
                from .task_obligations import valid_snapshot

                if not valid_snapshot(task["task_obligation"], task_id=args.task_id):
                    raise DispatchError(502, "coordinator returned invalid task obligation evidence")
    except DispatchError as exc:
        if exc.status_code == 404:
            return _core()._emit({"exists": False, "detail": "no such task"})
        print(f"agent-dispatch: coordinator error HTTP {exc.status_code}: {exc.detail}",
              file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"agent-dispatch: coordinator unreachable: {exc}", file=sys.stderr)
        return 1
    if restart_policy:
        return _core()._emit({
            "exists": True,
            "native_restart_policy": policy,
        })
    # A suspended task waiting on a `run --detach` waiter has no `owner` (it
    # holds no live session) -- that previously left `detail` blank, giving a
    # claims-ledger reader no insight into *why* the worktree still carries
    # this claim. Prefer the waiter's exact blocking-wait command when one is
    # active; fall back to the bare owner (an embodied task) otherwise.
    waiter = task.get("run_waiter")
    if waiter and waiter.get("command"):
        detail = "waiting: " + " ".join(str(part) for part in waiter["command"])
    else:
        detail = task.get("owner") or ""
    result = {"exists": True, "state": task.get("status"), "detail": detail}
    if "task_obligation" in task:
        result["task_obligation"] = task["task_obligation"]
        result["state"] = task["task_obligation"]["state"]
    return _core()._emit(result)


def _cmd_show(args: argparse.Namespace) -> int:
    with _core()._client(args) as c:
        task = c.get(args.task_id)
        # Surface the accumulated append-only progress log alongside the task, so
        # a (re-)embodied worker reads its goal, done-criteria, AND recorded
        # progress in one call and resumes from it rather than restarting.
        task = dict(task)
        task["progress_log"] = c.progress_log(args.task_id)
        if getattr(args, "history", False):
            task["attachments"] = c.attachments(args.task_id)
    from . import tracking
    from .client_authority import qualify_task

    enriched = tracking.enrich_task(_core()._enrich(qualify_task(args, task)))
    raw_fmt = getattr(args, "out_format", None)
    if raw_fmt is None:
        return _core()._emit(enriched)
    from .cli_convergence import emit_formatted

    return emit_formatted(enriched, raw_fmt=raw_fmt, default_emit=_core()._emit)

def _cmd_claimant(args: argparse.Namespace) -> int:
    """task -> claiming worktree: resolve which worktree owns a task.

    The inbound-ledger reverse of ``worktree-status`` (worktree -> its tasks).
    Report durable pool placement separately from execution ownership and pins.
    """
    with _core()._client(args) as c:
        task = c.get(args.task_id)
    status = task.get("status")
    owner = task.get("owner")
    claimed = bool(owner) and status in ("claimed", "started", "suspended", "submitted")
    snapshot = task.get("task_obligation") or {}
    has_placement = (
        isinstance(snapshot, dict) and "pool_placement" in snapshot
        and snapshot.get("state") == status and snapshot.get("generation") == task.get("generation")
    )
    placement = snapshot.get("pool_placement") if has_placement else None
    workspace = placement and placement["workspace"]
    source: str | None
    if workspace:
        machine, worktree = workspace["machine"], workspace["worktree"]
        source = "assignment"
    elif claimed:
        machine, worktree = _core()._split_owner(owner)
        source = "owner"
    else:
        # Not yet claimed -- surface the pin (intended claimant), if any.
        machine = task.get("target_machine")
        worktree = task.get("target_worktree")
        source = "target" if worktree else None
    result = {
        "task_id": args.task_id,
        "status": status,
        "claimed": claimed,
        "worker_id": owner if claimed else None,
        "machine": machine,
        "worktree": worktree,
        "resolved_from": source,
        "owner_session_id": task.get("owner_session_id"),
        "repo": task.get("repo"),
    }
    if has_placement:
        result["pool_assignment"] = placement["assignment"] if placement else None
    return _core()._emit(_core()._enrich(result))

def _cmd_yield(args: argparse.Namespace) -> int:
    worker_id = _core()._resolve_owner(args, verb="yield")
    if worker_id is None:
        return 2
    exclude = args.exclude
    if not exclude and getattr(args, "exclude_self", None):
        machine, worktree = _core()._identity(args)
        if args.exclude_self == "worktree" and worktree:
            exclude = f"worktree:{worktree}"
        elif args.exclude_self == "machine" and machine:
            exclude = f"machine:{machine}"
    with _core()._client(args) as c:
        return _core()._emit(c.yield_task(args.task_id, worker_id, note=args.note, exclude=exclude))

def _cmd_start(args: argparse.Namespace) -> int:
    generation = getattr(args, "pool_generation", None)
    recovery = getattr(args, "pool_recovery_revision", None)
    native = getattr(args, "owner_session_id", None)
    if recovery is not None and (recovery < 1 or generation is None):
        print(
            "agent-dispatch start: --pool-recovery-revision requires a positive revision "
            "and --pool-generation",
            file=sys.stderr,
        )
        return 2
    if generation is not None and (generation < 1 or not native or not native.strip()):
        print(
            "agent-dispatch start: --pool-generation requires a positive generation "
            "and --owner-session-id for the actual native conversation",
            file=sys.stderr,
        )
        return 2
    worker_id = _core()._resolve_owner(args, verb="start")
    if worker_id is None:
        return 2
    with _core()._client(args) as c:
        if generation is not None:
            return _core()._emit(c.start_pool_task(
                args.task_id, worker_id, owner_session_id=native,
                expected_generation=generation,
                **({"recovery_revision": recovery} if recovery is not None else {}),
            ))
        return _core()._emit(
            c.start(args.task_id, worker_id, owner_session_id=native)
            if native else c.start(args.task_id, worker_id)
        )

def _cmd_suspend(args: argparse.Namespace) -> int:
    if getattr(args, "for_update", False):
        refresh_id = getattr(args, "refresh_id", None)
        if not refresh_id or not str(refresh_id).strip():
            print("agent-dispatch suspend --for-update requires --refresh-id <id>", file=sys.stderr)
            return 2
        if args.no_cooldown or args.cooldown_seconds is not None:
            print("--for-update cannot be combined with --cooldown-seconds or --no-cooldown", file=sys.stderr)
            return 2
        worker_id = _core()._resolve_owner(args, verb="suspend")
        if worker_id is None:
            return 2
        with _core()._client(args) as c:
            return _core()._emit(
                c.suspend_for_update(
                    args.task_id,
                    worker_id,
                    refresh_id=str(refresh_id).strip(),
                    reason=args.reason,
                )
            )
    worker_id = _core()._resolve_owner(args, verb="suspend")
    if worker_id is None:
        return 2
    if args.no_cooldown and args.cooldown_seconds is not None:
        print("--no-cooldown and --cooldown-seconds are mutually exclusive", file=sys.stderr)
        return 2
    kwargs: dict[str, Any] = {}
    if args.no_cooldown:
        kwargs["cooldown_seconds"] = None
    elif args.cooldown_seconds is not None:
        kwargs["cooldown_seconds"] = args.cooldown_seconds
    with _core()._client(args) as c:
        return _core()._emit(c.suspend(args.task_id, worker_id, reason=args.reason, **kwargs))


def _cmd_refresh(args: argparse.Namespace) -> int:
    with _core()._client(args) as c:
        if getattr(args, "status", False):
            return _core()._emit(c.get_refresh(args.task_id))
        sender = getattr(args, "sender", None) or _core()._hold_actor(args)
        return _core()._emit(
            c.request_refresh(
                args.task_id,
                reason=args.reason,
                grace_seconds=args.grace_seconds,
                request_id=args.request_id,
                sender=sender,
                dry_run=bool(getattr(args, "dry_run", False)),
            )
        )

def _cmd_resume(args: argparse.Namespace) -> int:
    worker_id = _core()._resolve_owner(args, verb="resume")
    if worker_id is None:
        return 2
    with _core()._client(args) as c:
        return _core()._emit(
            c.resume(
                args.task_id,
                worker_id,
                wake=args.wake,
                message=args.message,
            )
        )

def _cmd_release(args: argparse.Namespace) -> int:
    worker_id = _core()._resolve_owner(args, verb="release")
    if worker_id is None:
        return 2
    with _core()._client(args) as c:
        return _core()._emit(c.release(args.task_id, worker_id, reason=args.reason))

def _cmd_pause(args: argparse.Namespace) -> int:
    with _core()._client(args) as c:
        return _core()._emit(
            c.set_hold(
                args.task_id,
                reason=args.reason,
                actor=_core()._hold_actor(args),
                expected_status=args.expected_status,
            )
        )

def _cmd_unpause(args: argparse.Namespace) -> int:
    with _core()._client(args) as c:
        return _core()._emit(
            c.clear_hold(
                args.task_id,
                actor=_core()._hold_actor(args),
                expected_status=args.expected_status,
            )
        )

def _cmd_unexclude(args: argparse.Namespace) -> int:
    with _core()._client(args) as c:
        return _core()._emit(
            c.clear_exclude(
                args.task_id,
                exclude=args.exclude,
                actor=_core()._hold_actor(args),
                expected_status=args.expected_status,
            )
        )

def _cmd_embody_interactive(args: argparse.Namespace) -> int:
    """Run Phase 1's interactive-embodiment transaction and print its result.

    The caller (an operator's own shell, or the Picker acting on their
    behalf) is the machine the new/resumed worktree lives on -- resolved from
    CWD via agent-worktrees, or an explicit ``--machine`` override for a
    CWD-neutral caller (e.g. a service acting on an operator's request).
    """
    from .identity import resolve_machine
    from .interactive_embody import InteractiveEmbodimentError, launch_interactive_embodiment

    machine = getattr(args, "machine", None) or resolve_machine()
    if not machine:
        print(
            "agent-dispatch: could not resolve this machine's identity "
            "(agent-worktrees absent?). Pass --machine explicitly.",
            file=sys.stderr,
        )
        return 2
    with _core()._client(args) as c:
        try:
            result = launch_interactive_embodiment(
                c,
                args.task_id,
                machine=machine,
                project=args.project,
                route=_core()._spawn_route(args),
            )
        except InteractiveEmbodimentError as exc:
            print(f"agent-dispatch: {exc}", file=sys.stderr)
            return 1
    return _core()._emit(result)

def _cmd_force_stop(args: argparse.Namespace) -> int:
    from .force_stop import ForceStopError, force_stop
    from .identity import resolve_machine

    actor = getattr(args, "actor", None) or _core()._owner_from_identity(args)
    with _core()._client(args) as c:
        try:
            result = force_stop(
                c,
                args.task_id,
                local_machine=getattr(args, "machine", None) or resolve_machine(),
                actor=actor,
            )
        except ForceStopError as exc:
            print(f"agent-dispatch: {exc}", file=sys.stderr)
            return 1
    return _core()._emit(result)

def _cmd_confirm(args: argparse.Namespace) -> int:
    """The Completion Review card's Confirm action -- corroborate a
    completion claim and close the task for good."""
    actor = args.actor or _core()._owner_from_identity(args)
    with _core()._client(args) as c:
        return _core()._emit(
            c.confirm(
                args.task_id,
                actor=actor,
                expected_status=args.expected_status,
            )
        )

def _cmd_reopen(args: argparse.Namespace) -> int:
    """The Completion Review card's Re-queue-with-steering action -- return
    a submitted-but-not-yet-completed task to queued, progress preserved,
    optionally attaching new operator steer fields atomically."""
    steer_fields: dict[str, str] | None = None
    if args.field:
        steer_fields = {}
        for item in args.field:
            key, sep, value = item.partition("=")
            if not sep:
                print(
                    f"agent-dispatch: --field must be key=value (got {item!r})",
                    file=sys.stderr,
                )
                return 2
            steer_fields[key.strip()] = value
    sender = args.sender or _core()._owner_from_identity(args)
    with _core()._client(args) as c:
        return _core()._emit(
            c.reopen_completed(
                args.task_id,
                reason=args.reason,
                steer_fields=steer_fields,
                sender=sender,
                expected_status=args.expected_status,
            )
        )

def _cmd_progress(args: argparse.Namespace) -> int:
    worker_id = _core()._resolve_owner(args, verb="progress")
    if worker_id is None:
        return 2
    with _core()._client(args) as c:
        return _core()._emit(
            c.progress(
                args.task_id,
                worker_id,
                phase=args.phase or "",
                summary=args.summary,
                blocker=args.blocker,
                pr=args.pr,
            )
        )

def _cmd_focus(args: argparse.Namespace) -> int:
    try:
        return _focus_from_status_core(args)
    except WorktreeMachineIdentityError as exc:
        print(f"agent-dispatch: cannot read worktree focus: {exc}", file=sys.stderr)
        return 1


def _focus_from_status_core(args: argparse.Namespace) -> int:
    # worktree-status-core convergence: a worktree's "focus" IS its status-core
    # summary on the worktree record (the single owning layer). There is no
    # parallel focus store -- writes forward through the `agent-worktrees status`
    # verb (single-writer contract) and reads DERIVE from `agent-worktrees list
    # --json`. `progress` stays task-scoped; only this worktree-scoped focus
    # converges.
    from .identity import aw_list_records, aw_set_summary

    def _focus_row(w: dict[str, Any]) -> dict[str, object]:
        identity = parse_machine_identity(w)
        row: dict[str, object] = {
            "machine": identity.execution_machine if identity is not None else w.get("machine"),
            "worktree": w.get("id"),
            "focus": (w.get("summary") or "").strip(),
            "updated_at": w.get("status_note_at"),
        }
        if identity is not None:
            row["machine_identity"] = identity.to_record_fields()
        return row

    if args.list:
        rows = [
            _focus_row(w)
            for w in aw_list_records(machine=args.machine)
            if (w.get("summary") or "").strip()
        ]
        return _core()._emit(rows)

    machine, worktree = _core()._identity(args)
    if not machine or not worktree:
        print(
            "agent-dispatch: could not resolve this worktree's identity — run "
            "inside a worktree, or pass --machine and --worktree.",
            file=sys.stderr,
        )
        return 2

    if not args.focus_text:
        # Show this worktree's current focus (its status-core summary).
        mine = [w for w in aw_list_records(machine=machine) if w.get("id") == worktree]
        return _core()._emit(
            _focus_row(mine[0]) if mine and (mine[0].get("summary") or "").strip() else {}
        )

    # Write-through to the status core (never a parallel store). The write
    # always targets the CWD worktree via the `agent-worktrees status` verb.
    if not aw_set_summary(args.focus_text):
        print(
            "agent-dispatch: focus write-through failed (agent-worktrees status "
            "unavailable, or not inside a worktree).",
            file=sys.stderr,
        )
        return 2
    return _core()._emit(
        {
            "machine": machine,
            "worktree": worktree,
            "focus": args.focus_text.strip(),
        }
    )

def _cmd_complete(args: argparse.Namespace) -> int:
    # Owner is optional: a worker that claimed under its CWD identity can
    # complete with just the task id -- we resolve the same machine/worktree
    # owner. This is what lets a taken-over successor finish a handoff task with
    # one clean command (`agent-dispatch complete <id>`) once the goal is met.
    worker_id = _core()._resolve_owner(args, verb="complete")
    if worker_id is None:
        return 2
    try:
        result = _core()._read_result(args)
    except (OSError, ValueError) as exc:
        print(f"agent-dispatch: invalid result: {exc}", file=sys.stderr)
        return 2
    with _core()._client(args) as c:
        return _core()._emit(
            c.complete(
                args.task_id,
                worker_id,
                result_ref=args.result_ref,
                result=result,
            )
        )

def _cmd_abandon(args: argparse.Namespace) -> int:
    from . import reattach as _reattach

    with _core()._client(args) as c:
        try:
            result = _reattach.cli_abandon(c, args)
        except _reattach.AbandonRefused as exc:
            print(f"agent-dispatch abandon: {exc}", file=sys.stderr)
            return 2
    return _core()._emit(result)

def _cmd_reattach(args: argparse.Namespace) -> int:
    """Reattach a terminal task's still-live session (Phase 9 / copilot-extensions#2884)."""
    from . import reattach as _reattach

    with _core()._client(args) as c:
        try:
            result = _reattach.reattach(
                c, args.task_id, args.session_id, host=args.host, resume=not args.no_resume
            )
        except _reattach.ReattachError as exc:
            print(f"agent-dispatch reattach: {exc}", file=sys.stderr)
            return 1
    return _core()._emit(result.as_dict())
