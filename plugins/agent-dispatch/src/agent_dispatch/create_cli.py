"""Task creation / spawn CLI commands extracted from ``__main__.py``."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import uuid
from types import ModuleType
from typing import Any, cast

from .client import DispatchClient, DispatchError
from .loop_commands import _resolve_cli_module


def _core() -> ModuleType:
    return cast(ModuleType, _resolve_cli_module())


_REPO_UNRESOLVED = (
    "agent-dispatch: could not resolve the calling repo (lane). Run inside a repo/"
    "worktree, or pass --repo <name|remote>. Tasks are scoped per repo, so a lane "
    "is required."
)


def _cmd_create(args: argparse.Namespace) -> int:
    if getattr(args, "idem_key", None) is not None:
        from .cli_convergence import run_keyed_or_tracked_create

        return run_keyed_or_tracked_create(args, _core(), _cmd_create_unkeyed)
    return _cmd_create_unkeyed(args)


def _cmd_create_unkeyed(args: argparse.Namespace) -> int:
    if (
        getattr(args, "execution_mode", "legacy") == "coordination"
        and getattr(args, "spawn", False)
    ):
        print("agent-dispatch create: coordination tasks cannot use --spawn", file=sys.stderr)
        return 2
    repo = _core()._scope_repo(args)
    if not repo:
        print(_core()._REPO_UNRESOLVED, file=sys.stderr)
        return 2
    # Cross-machine dispatch (Phase 8 8a): an embody spawn targeted at *another*
    # machine runs the whole create+embody THERE over the SSH mesh, so
    # the task lives on the target's coordinator and the autopilot session runs
    # + completes on the target. agent-dispatch is per-host, so there is no local
    # task in this path.
    from . import remote_dispatch

    if remote_dispatch.is_cross_machine(args):
        from .client_authority import client_authority

        if client_authority(args) != "legacy":
            raise DispatchError(
                400, "an explicit task authority cannot switch to another machine's queue; "
                "enqueue with --target-machine and let that machine's supervisor acquire it",
            )
        return cast(int, _core()._dispatch_cross_machine(args, repo))
    payload_inline = args.payload_inline
    if args.remote_create_envelope:
        if args.payload_file or args.payload_inline is not None:
            print(
                "agent-dispatch create: --remote-create-envelope cannot be "
                "combined with --payload-file/--payload-inline",
                file=sys.stderr,
            )
            return 2
        try:
            envelope = json.loads(_core()._read_payload_file(args.remote_create_envelope))
        except (OSError, ValueError) as exc:
            print(
                f"agent-dispatch create: invalid remote create envelope: {exc}",
                file=sys.stderr,
            )
            return 2
        if (
            not isinstance(envelope, dict)
            or set(envelope) != {"payload", "producer_capability"}
            or (envelope["payload"] is not None and not isinstance(envelope["payload"], str))
            or not isinstance(envelope["producer_capability"], str)
            or not envelope["producer_capability"]
        ):
            print(
                "agent-dispatch create: remote create envelope must contain "
                "exactly payload (string or null) and producer_capability "
                "(non-empty string)",
                file=sys.stderr,
            )
            return 2
        payload_inline = envelope["payload"]
        args.producer_capability = envelope["producer_capability"]
    elif args.payload_file:
        payload_inline = _core()._read_payload_file(args.payload_file)
    producer_capability = args.producer_capability
    producer_tuple_without_capability = all(
        value is not None
        for value in (
            args.source,
            args.producer_id,
            args.producer_generation,
            args.producer_request_id,
        )
    )
    if producer_capability is None and producer_tuple_without_capability:
        producer_capability = _core().producer_capability_value()
    producer_fence_requested = any(
        value is not None
        for value in (
            args.producer_id,
            args.producer_generation,
            producer_capability,
            args.producer_request_id,
        )
    )
    claim_as = None
    if getattr(args, "claim", False):
        claim_as = _core()._owner_from_identity(args)
        if claim_as is None:
            print(
                "agent-dispatch create --claim: could not resolve this worktree's "
                "identity to claim as; run inside a worktree or pass "
                "--machine/--worktree.",
                file=sys.stderr,
            )
            return 2
    labels = list(args.label or [])
    if getattr(args, "criteria_json", None):
        try:
            criteria = json.loads(args.criteria_json)
        except ValueError as exc:
            print(
                f"agent-dispatch create: --criteria-json must be valid JSON: {exc}",
                file=sys.stderr,
            )
            return 2
        if not isinstance(criteria, list) or any(
            not isinstance(item, str) or not item for item in criteria
        ):
            print(
                "agent-dispatch create: --criteria-json must be a JSON array of "
                "non-empty strings",
                file=sys.stderr,
            )
            return 2
        labels.extend(criteria)
    with _core()._client(args) as c:
        before_rpc = getattr(args, "_before_create_rpc", None)
        if callable(before_rpc):
            before_rpc()
        task = c.create(
            args.title,
            repo=repo,
            category=getattr(args, "category", "work"),
            execution_mode=getattr(args, "execution_mode", "legacy"),
            prompt=args.prompt,
            proposed=args.proposed,
            requires=args.require or [],
            excludes=args.exclude or [],
            affinity=_core()._parse_affinity(args.affinity),
            labels=labels,
            payload_ref=args.payload_ref,
            payload_inline=payload_inline,
            target_machine=args.target_machine,
            target_worktree=args.target_worktree,
            target_repo=args.target_repo,
            exclusive_key=args.exclusive_key,
            supersede_exclusive_key=args.supersede_exclusive_key,
            source=args.source,
            origin_ref=args.origin_ref,
            evaluator_ref=args.evaluator_ref,
            require_verification=args.require_verification,
            dedup_key=args.dedup_key,
            standing_parent_id=getattr(args, "standing_parent", None),
            producer_scope=(
                {"repo": repo, "source": args.source} if producer_fence_requested else None
            ),
            producer_id=args.producer_id,
            producer_generation=args.producer_generation,
            producer_capability=producer_capability,
            producer_request_id=args.producer_request_id,
            goal=args.goal,
            done_criteria=args.done_criteria,
            not_before=args.not_before,
            claim_as=claim_as,
            creation_intent=getattr(args, "_creation_intent", None),
        )
        create_disposition = getattr(c, "last_create_disposition", None)
        from .client_authority import qualify_task

        task = qualify_task(args, task)
        on_created = getattr(args, "_on_task_created", None)
        if callable(on_created):
            task = cast(dict[str, Any], on_created(task, create_disposition, c))
        elif getattr(args, "idem_key", None) is None and os.environ.get("CE_JOB_ID", "").strip():
            from .cli_convergence import record_created_task_artifact

            record_created_task_artifact(str(repo), task)
    if claim_as is not None:
        # Signal whether THIS call won the create-and-claim (mine now) or lost the
        # dedup race (the subject was already taken by someone else).
        won = task.get("owner") == claim_as and task.get("status") == "claimed"
        return cast(int, _core()._emit(_core()._enrich({**task, "claimed_by_me": won})))
    if args.spawn and not args.proposed:
        _core()._spawn_worker_for(args, task)
    return cast(int, _core()._emit(_core()._enrich(task)))

def _cmd_producer_fence(args: argparse.Namespace) -> int:
    """Inspect or atomically hand create authority to a producer generation."""
    repo = _core()._scope_repo(args)
    if not repo:
        print(
            "agent-dispatch producer-fence: could not resolve the repo lane; "
            "run inside a repo or pass --repo",
            file=sys.stderr,
        )
        return 2
    with _core()._client(args) as c:
        if args.producer_fence_command == "status":
            return cast(int, _core()._emit(c.producer_scope_status(repo, args.source)))
        if args.producer_fence_command == "handoff":
            return cast(int, _core()._emit(
                c.handoff_producer_scope(
                    repo,
                    args.source,
                    producer_id=args.producer_id,
                    expected_generation=args.expected_generation,
                    required_label=args.required_label,
                ))
            )
    return 2

def _cmd_propose(args: argparse.Namespace) -> int:
    """Draft an unclaimable ``proposed`` task (the propose -> queue lifecycle).

    Identical to ``create`` but the task is always ``proposed`` (unclaimable) and is
    never claimed or spawned -- a proposal is a *plan*, committed to binding later
    with ``queue <id>``. Rejects the execution-only flags ``--claim`` / ``--spawn``
    rather than silently ignoring them.
    """
    if getattr(args, "claim", False) or getattr(args, "spawn", False):
        print(
            "agent-dispatch propose: a proposed draft is not claimed or spawned; use "
            "'create' for that, or 'queue <id>' after proposing to make it claimable",
            file=sys.stderr,
        )
        return 2
    args.proposed = True
    return cast(int, _core()._cmd_create(args))

def _read_payload_file(path: str) -> str:
    """Read a payload file, or stdin when ``path`` is ``-``."""
    if path == "-":
        return sys.stdin.read()
    with open(path, encoding="utf-8") as fh:
        return fh.read()

def _dispatch_cross_machine(args: argparse.Namespace, repo: str) -> int:
    """SSH-push the create+embody to the target machine (Phase 8 8a)."""
    from . import remote_dispatch

    payload: str | None = None
    if args.payload_file:
        payload = _core()._read_payload_file(args.payload_file)
    elif args.payload_inline:
        payload = args.payload_inline
    try:
        result = remote_dispatch.dispatch_to_remote(
            args.target_machine, args, repo=repo, payload=payload
        )
    except remote_dispatch.RemoteDispatchUnavailable as exc:
        print(
            f"agent-dispatch: cross-machine dispatch to {args.target_machine!r} "
            f"unavailable ({exc}); nothing was queued",
            file=sys.stderr,
        )
        return 2
    if result.stdout:
        print(result.stdout, end="")
    if result.returncode != 0:
        diagnosis = remote_dispatch.diagnose_remote_failure(
            args.target_machine, result.returncode, result.stderr
        )
        print(
            f"agent-dispatch: remote dispatch to {args.target_machine!r} failed -- "
            f"{diagnosis}; nothing was queued on {args.target_machine!r}",
            file=sys.stderr,
        )
        return result.returncode
    return 0

def _spawn_worker_for(args: argparse.Namespace, task: dict[str, Any]) -> None:
    """Reserve the spawn atomically, then spawn a worker **exactly once**.

    The spawn is gated on an **atomic spawn reservation** taken from the
    coordinator before launching anything. This closes the gap between the
    queue's transactional dedup/claim and the non-transactional spawn: a dedup
    collision (``create --spawn`` on an existing ``dedup_key``), a racing second
    ``create --spawn``, or a re-poll can never double-spawn -- exactly one caller
    wins the reservation and spawns; the rest skip. If no active reservation can
    be taken (one already exists), this returns without spawning.
    """
    task_id = task["id"]
    args._spawn_phase_settled = False
    reserved_by = f"cli:{uuid.uuid4().hex[:8]}"
    # Resolve (and validate) the worker's coordinator routing BEFORE reserving,
    # so an invalid raw --url target fails loud without leaking a reservation.
    route = _core()._spawn_route(args)
    try:
        with _core()._client(args) as c:
            from .session_origin import reservation_options
            origin_options = (
                reservation_options(c) if getattr(args, "spawn_backend", "bridge") == "embody"
                and task.get("source") != "ci-repair" else {}
            )
            resp = c.reserve_spawn(
                task_id, reserved_by=reserved_by,
                **origin_options,
                **({"driver": "ordinary-bridge"} if getattr(args, "spawn_backend", "bridge") == "bridge" else {}),
                **({"allocation_revision": args.allocation_revision}
                   if getattr(args, "allocation_revision", None) is not None else {}),
            )
    except DispatchError as exc:
        # Fail safe: if we cannot reserve, we do NOT spawn (better to leave the
        # task queued than risk a second autonomous worker).
        print(
            f"agent-dispatch: --spawn skipped (could not reserve spawn: {exc}); "
            f"task {task_id} remains durable; reservation admission is unproven",
            file=sys.stderr,
        )
        if getattr(args, "spawn_backend", "bridge") == "bridge":
            raise SystemExit(1) from exc
        return
    if not resp.get("reserved"):
        args._spawn_phase_settled = True
        res = resp.get("reservation", {})
        print(
            f"agent-dispatch: --spawn skipped -- task {task_id} already has an "
            f"active spawn ({res.get('key')} is {res.get('state')}); not spawning "
            "a second worker",
            file=sys.stderr,
        )
        return

    reservation = resp["reservation"]
    key = reservation["key"]
    spawn_task = task
    prepared = None
    ownership = "unknown"
    from . import bridge, embody, remote_dispatch, session_acquisition
    from .workspace_binding import record_prepared
    from .spawn_factories import SpawnPreparationRetained

    try:
        interface = "cli" if getattr(args, "spawn_backend", "bridge") == "embody" else "acp"
        if interface == "acp":
            with _core()._client(args) as c:
                _spawn_ordinary_worker(args, task, reservation, c, route=route)
            return
        with _core()._client(args) as c:
            prepared = embody.prepare_reusable_worktree(
                task,
                reservation,
                project=reservation.get("allocation_project") or (
                    bridge.registered_agent_project(getattr(args, "spawn_agent", "task-worker"), strict=True)
                    if interface == "acp" else embody.project_for_task(task)
                ),
                interface=interface,
                driver="agent-dispatch",
                supervisor=reserved_by,
                allocation_client=c,
            )
        worktree = str(prepared["worktree"])
        ownership = str(prepared.get("ownership") or "unknown")
        with _core()._client(args) as c:
            record_prepared(
                c, reservation, prepared, driver="agent-dispatch",
                creating_host=remote_dispatch.local_machine(),
            )
        spawn_task = session_acquisition.spawn_snapshot(
            task, reservation, worktree, prepared, ownership, bool(prepared.get("replaced")),
        )
    except SpawnPreparationRetained as exc:
        from .workspace_binding import defer_pending_creation
        from .spawn_factories import SpawnPreparationPending

        deferred = False
        if isinstance(exc, SpawnPreparationPending):
            with _core()._client(args) as c:
                deferred = defer_pending_creation(c, key, exc)
        if not deferred:
            args._spawn_phase_settled = True
        action = "allocation pending; replay retained creation key" if deferred else "workspace retained for repair"
        print(f"agent-dispatch: {action}: {exc}", file=sys.stderr)
        return
    except (DispatchError, embody.EmbodyUnavailable, bridge.BridgeUnavailable) as exc:
        if prepared is not None and ownership == "created":
            args._spawn_phase_settled = True
        else:
            try:
                with _core()._client(args) as c:
                    c.fail_spawn(key, detail=f"worktree create failed: {exc}")
            except DispatchError:
                pass
        print(
            f"agent-dispatch: --spawn skipped (could not create worktree: {exc}); "
            + (
                f"reservation {key} retained for repair"
                if prepared is not None and ownership == "created"
                else f"task {task_id} left queued for any worker to claim"
            ),
            file=sys.stderr,
        )
        return
    spawned = _core()._do_spawn(args, spawn_task, route=route)
    try:
        with _core()._client(args) as c:
            if spawned is None:
                c.fail_spawn(key, detail="no spawn mechanism available; workspace retained")
            else:
                result, via, handle = spawned
                if handle.get("deferred"):
                    c.defer_spawn(key, detail=result.stderr or "acquisition awaits reconciliation")
                elif result.returncode != 0:
                    detail = f"{via} exited {result.returncode}"
                    if spawn_task.get("spawn_worktree_ownership") == "created" and not handle.get("preserve_workspace"):
                        _core()._release_failed_created_spawn(
                            c,
                            key,
                            worktree=str(spawn_task["spawn_worktree"]),
                            session_id=handle.get("session"),
                            detail=detail,
                            body_absent=bool(handle.get("not_started")),
                            project=spawn_task.get("spawn_allocation_project"),
                            worktree_path=spawn_task.get("spawn_worktree_path"),
                            allocation_reservation_key=spawn_task.get("spawn_allocation_reservation_key"),
                            finished_startup_revision=reservation.get("startup_revision"),
                        )
                    else:
                        c.fail_spawn(key, detail=detail)
                else:
                    c.record_spawn(
                        key,
                        session_handle=handle.get("session"),
                        worktree=handle.get("worktree"),
                        startup_complete=True,
                        startup_revision=reservation.get("startup_revision"),
                    )
                    args._spawn_phase_settled = True
    except DispatchError:
        # Best-effort bookkeeping -- the spawn itself already ran and was
        # reported; a coordinator hiccup here must not crash `create`.
        pass


def _release_failed_created_spawn(
    client: DispatchClient,
    key: str,
    *,
    worktree: str,
    session_id: str | None,
    detail: str,
    body_absent: bool,
    project: str | None = None,
    worktree_path: str | None = None,
    allocation_reservation_key: str | None = None,
    finished_startup_revision: int | None = None,
) -> None:
    """Fence and synchronously conclude a one-shot spawn's created checkout."""
    from . import embody
    from .supervisor import Supervisor

    client.request_spawn_release(
        key,
        detail=detail,
        disposition="failed",
        finished_startup_revision=finished_startup_revision if body_absent else None,
    )
    try:
        outcome = embody.conclude_dispatch_attempt(
            worktree,
            session_id,
            allocation_reservation_key or key,
            project=project, worktree_path=worktree_path,
        )
    except embody.DisposableConclusionError as exc:
        outcome = {
            "action": "failed",
            "reason": str(exc)[:300],
        }
        conclusion_detail = json.dumps(
            outcome,
            sort_keys=True,
            separators=(",", ":"),
        )
        if body_absent:
            client.retire_spawn(
                key,
                exact_absence=True,
                detail=f"{detail}; attempt conclusion failed",
                conclusion_state="pending",
                conclusion_detail=conclusion_detail,
            )
        else:
            client.record_spawn_conclusion(
                key,
                conclusion_state="pending",
                conclusion_detail=conclusion_detail,
            )
        return
    state = Supervisor._conclusion_state(outcome)
    conclusion_detail = json.dumps(
        outcome,
        sort_keys=True,
        separators=(",", ":"),
    )
    if not body_absent:
        client.record_spawn_conclusion(
            key,
            conclusion_state=state,
            conclusion_detail=conclusion_detail,
        )
        return
    action = str(outcome.get("action") or "unknown")
    reason = str(outcome.get("reason") or "")
    suffix = f"attempt conclusion {action}"
    if reason:
        suffix += f" ({reason})"
    client.retire_spawn(
        key,
        exact_absence=True,
        detail=f"{detail}; {suffix}",
        conclusion_state=state,
        conclusion_detail=conclusion_detail,
    )


def _embody_handle(result: subprocess.CompletedProcess[str]) -> dict[str, str | None]:
    """Best-effort extract the session/worktree handle from ``embody --json``."""
    from . import embody

    return embody.parse_handle(result)

def _spawn_route(args: argparse.Namespace) -> str:
    """Coordinator routing intent to hand a **locally-spawned** worker, as an
    ``agent-dispatch`` flag fragment.

    A spawned local body reaches its coordinator by discovery or a stable
    moniker, never a raw endpoint: the default local path yields ``""`` (the
    worker rediscovers the live local coordinator, so a zero-downtime port cutover
    is transparent). Explicit central/local authority retains ``--shared`` or
    ``--local`` respectively. A raw ``--url`` is refused -- baking a raw, possibly-dynamic
    endpoint into a worker is the exact foot-gun this routing avoids; route by the
    default local coordinator, ``--shared``, or fleet mode
    (``--pool``/``--origin``, which routes by machine alias).
    """
    if getattr(args, "url", None):
        raise SystemExit(
            "agent-dispatch: a spawned worker cannot be pinned to a raw --url "
            "coordinator; route it by the default local coordinator, --shared, or "
            "fleet mode (--pool/--origin)"
        )
    from .client_authority import client_authority

    authority = client_authority(args)
    return {"central": " --shared", "local": " --local"}.get(authority, "")

def _spawn_ordinary_worker(
    args: argparse.Namespace, task: dict[str, Any], reservation: dict[str, Any],
    client: DispatchClient, *, route: str,
) -> None:
    from . import bridge, ordinary_bridge
    key = reservation["key"]
    published = False
    try:
        spawned = _core()._do_spawn(
            args, {**task, "spawn_reservation_key": key, "_spawn_client": client}, route=route,
        )
        if spawned is None:
            client.fail_spawn(key, detail="ordinary bridge unavailable before creation")
            print(f"agent-dispatch: ordinary spawn unavailable; reservation {key} failed", file=sys.stderr)
            raise SystemExit(1)
        result, _, handle = spawned
        if handle.get("retained"):
            args._spawn_phase_settled = True
            print(f"agent-dispatch: reservation {key} retained for explicit repair: {result.stderr}", file=sys.stderr)
        elif handle.get("deferred"):
            client.defer_spawn(key, detail=result.stderr)
            print(f"agent-dispatch: ordinary send deferred; reservation {key}: {result.stderr}", file=sys.stderr)
        elif result.returncode:
            client.fail_spawn(key, detail=result.stderr)
            print(f"agent-dispatch: ordinary spawn failed; reservation {key}: {result.stderr}", file=sys.stderr)
        else:
            client.record_spawn(key, session_handle=handle["session"], worktree=handle["worktree"],
                                session_info=handle["session_info"], startup_complete=True,
                                startup_revision=reservation.get("startup_revision"))
            published = True
            args._spawn_phase_settled = True
            if not args.run_async:
                observation = ordinary_bridge.observe(handle)
                if observation.returncode:
                    print(f"agent-dispatch: prompt accepted; observation failed: {observation.stderr}", file=sys.stderr)
                    raise SystemExit(observation.returncode or 1)
                elif observation.stdout:
                    print(observation.stdout, end="")
        if result.returncode:
            raise SystemExit(result.returncode)
    except (DispatchError, ordinary_bridge.CreatedAgentUnrecorded, bridge.BridgeUnavailable) as exc:
        stage = "prompt accepted; observation failed" if published else "ordinary spawn bookkeeping failed"
        print(f"agent-dispatch: {stage}; reservation {key} retained: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


def _do_spawn(
    args: argparse.Namespace, task: dict[str, Any], *, route: str = "",
) -> tuple[subprocess.CompletedProcess[str], str, dict[str, Any]] | None:
    """Launch a worker for a task (best effort); return ``(result, via, handle)``.

    Both explicit CLI ``embody`` and default ACP ``bridge`` acquire through
    bridge. Missing capabilities never authorize switching execution mode.
    """
    backend = getattr(args, "spawn_backend", "bridge")
    import subprocess
    from . import bridge, embody, ordinary_bridge, session_acquisition
    try:
        if backend == "bridge":
            from .ordinary_invocation import startup_seed
            prompt = startup_seed(task, task.get("_spawn_client"), route=route)
            handle = ordinary_bridge.start(
                task, client=task.get("_spawn_client"), agent=args.spawn_agent,
                prompt=prompt, project=embody.project_for_task(task),
                charter=getattr(args, "spawn_charter", None),
            )
            return subprocess.CompletedProcess([], 0, "", ""), "agent-bridge", handle
        worker_id = f"embody-{task.get('spawn_reservation_key')}" if backend == "embody" else f"dispatch-{task.get('spawn_reservation_key')}"
        prompt = embody.autopilot_worker_prompt(
            task["id"], worker_id=worker_id, route=route, explicit_worker_identity=False,
        )
        result = session_acquisition.acquire(
            task, mode="cli" if backend == "embody" else "acp",
            agent=args.spawn_agent,
            prompt=prompt,
            charter=getattr(args, "spawn_charter", None),
            project=task.get("spawn_allocation_project"),
            verify_timeout=getattr(args, "verify_timeout", 0) or 0,
            wait=not args.run_async,
        )
    except ordinary_bridge.CreatedAgentUnrecorded as exc:
        return subprocess.CompletedProcess([], 1, "", str(exc)), "agent-bridge", {"retained": True}
    except bridge.BridgeCarriedSessionBusy as exc:
        return (
            subprocess.CompletedProcess([], 1, "", str(exc)),
            "agent-bridge",
            {"deferred": True, "worktree": task.get("spawn_worktree")},
        )
    except bridge.BridgeUnavailable as exc:
        print(
            f"agent-dispatch: --spawn skipped ({exc}); task {task['id']} left queued "
            "for any worker to claim",
            file=sys.stderr,
        )
        return None
    _core()._report_spawn_result(result, task["id"], "agent-bridge")
    if result.returncode == 0 and result.stderr:
        print(f"agent-dispatch: {result.stderr}", file=sys.stderr)
    return (
        result,
        "agent-bridge",
        session_acquisition.handle(result) if result.returncode == 0 else {
            "not_started": True, "preserve_workspace": True,
        },
    )

def _report_spawn_result(result: subprocess.CompletedProcess[str], task_id: str, via: str) -> None:
    """Print a warning if a best-effort spawn subprocess reported failure."""
    if result.returncode != 0:
        print(
            f"agent-dispatch: spawn via {via} failed (exit {result.returncode}); "
            f"task {task_id} remains queued. stderr: {result.stderr.strip()[:400]}",
            file=sys.stderr,
        )

def _create_args_parent() -> argparse.ArgumentParser:
    """The shared argument surface for ``create`` and ``propose`` (an argparse parent).

    Both verbs enqueue a task from the identical inputs; ``propose`` just forces the
    ``proposed`` (unclaimable) state. Defining the args once keeps the two verbs from
    drifting.
    """
    cp = argparse.ArgumentParser(add_help=False)
    cp.add_argument("title", help="short, specific, self-contained summary of the work")
    cp.add_argument(
        "--prompt",
        default="",
        help="the task instruction -- describe the work fully enough to dedup "
        "against and to execute without extra context",
    )
    cp.add_argument(
        "--repo",
        help="lane (repo) this task belongs to: a local repo name or a remote "
        "URL. Default: the calling repo resolved from the CWD. Tasks stay "
        "in their producing repo's lane -- for a cross-repo *code* target "
        "use --target-repo and let the lane agent do it via working-cross-repo.",
    )
    cp.add_argument("--proposed", action="store_true", help="create as an unclaimable draft")
    cp.add_argument(
        "--claim",
        action="store_true",
        help="atomically create-AND-claim as this worktree (no queued gap). With "
        "--dedup-key <subject>, this is the lazy open-ended-pickup primitive: "
        "either mint the subject as mine, or (on a dedup collision) get back "
        "the row someone else already took -- see 'claimed_by_me' in the "
        "output to tell which.",
    )
    cp.add_argument(
        "--require", action="append", help="hard capability/identity token (repeatable)"
    )
    cp.add_argument(
        "--exclude",
        action="append",
        help="hard EXCLUSION token -- a worker whose capabilities/identity match "
        "any exclude is ineligible (anti-affinity; repeatable). E.g. "
        "'machine:host-a', 'worktree:foo', 'agent:reviewer'.",
    )
    cp.add_argument("--affinity", action="append", help="soft preference key=value (repeatable)")
    cp.add_argument("--label", action="append", help="free-form label (repeatable)")
    cp.add_argument(
        "--criteria-json",
        help="JSON array of label strings (e.g. from a picker's dynamically-"
        "sourced multichoice field, populated via 'agent-dispatch registrar "
        "vocabulary'); merged into --label. Rejected if not a JSON array of "
        "non-empty strings.",
    )
    cp.add_argument("--payload-ref")
    cp.add_argument("--payload-inline")
    cp.add_argument(
        "--payload-file",
        help="read the payload from a file (large payloads spill to a blob "
        "automatically); '-' reads from stdin",
    )
    cp.add_argument(
        "--remote-create-envelope",
        help=argparse.SUPPRESS,
    )
    cp.add_argument(
        "--target-machine",
        help="route the task to this machine. With `--spawn --spawn-backend "
        "embody` for another machine, dispatch runs there over the SSH "
        "mesh (Phase 8: create+embody land on the target's coordinator).",
    )
    cp.add_argument("--target-worktree")
    cp.add_argument("--target-repo")
    cp.add_argument(
        "--exclusive-key",
        help="logical resource whose spawned worker must be singleton across tasks",
    )
    cp.add_argument(
        "--supersede-exclusive-key",
        action="store_true",
        help="when creating a task with --exclusive-key, abandon older queued/"
        "proposed tasks carrying the same key",
    )
    cp.add_argument("--source")
    cp.add_argument("--category", choices=("work", "maintenance"), default="work")
    cp.add_argument(
        "--execution-mode", choices=("legacy", "coordination", "delegated"), default="legacy",
        help="coordination records ownership without worker allocation; delegated requests execution; "
        "legacy preserves existing caller behavior (default)",
    )
    cp.add_argument("--origin-ref")
    cp.add_argument("--evaluator-ref")
    cp.add_argument(
        "--require-verification",
        action="store_true",
        help="hold completion at submitted until an evaluator or explicit review confirms it",
    )
    cp.add_argument("--dedup-key")
    cp.add_argument(
        "--standing-parent",
        help="link this finite child to an accepted standing-charter task (requires coordinator support)",
    )
    cp.add_argument(
        "--producer-id",
        help="selected producer metadata for --producer-generation",
    )
    cp.add_argument(
        "--producer-generation",
        type=int,
        help="current create-authority generation for the producer scope",
    )
    cp.add_argument(
        "--producer-capability",
        help="opaque current-generation capability (default: AGENT_DISPATCH_PRODUCER_CAPABILITY)",
    )
    cp.add_argument(
        "--producer-request-id",
        help="mandatory idempotency identity for a managed producer create",
    )
    cp.add_argument(
        "--goal",
        help="durable objective the worker loops toward across turns/embodiments "
        "(the resumable-goal feature); a worker resumes it from recorded "
        "progress rather than restarting. Omit for a plain one-shot task.",
    )
    cp.add_argument(
        "--done-criteria",
        help="explicit criteria for when --goal is met; the worker completes only "
        "once it judges these satisfied (deferred completion).",
    )
    cp.add_argument("--not-before", type=float, default=0.0)
    cp.add_argument(
        "--spawn",
        action="store_true",
        help="after creating, spawn a worker to execute it (best effort)",
    )
    cp.add_argument(
        "--allocation-revision", type=int, default=None,
        help="with --spawn: explicitly replace a positively disposed allocation; retries retain the current revision",
    )
    cp.add_argument(
        "--spawn-backend",
        choices=["bridge", "embody"],
        default="bridge",
        help="how to embody the spawned worker: 'embody' = a CLI-backed "
        "autopilot session in a fresh parallel worktree (agent-worktrees "
        "embody -- the 'dispatch an agent to do X' path); 'bridge' "
        "(default) = a headless agent-bridge ACP worker",
    )
    cp.add_argument(
        "--spawn-charter",
        help="Target harness charter passed to ordinary headless Bridge create before the assigned task.",
    )
    cp.add_argument(
        "--spawn-agent",
        default="task-worker",
        help="agent-bridge agent name to spawn (bridge backend only; "  # marketplace-isolation: allow agent-bridge-management
        "default: task-worker)",
    )
    cp.add_argument(
        "--verify-timeout",
        type=int,
        default=0,
        help="embody backend: wait up to N seconds for the spawned mux session "
        "to come up before returning (default 0: don't wait)",
    )
    cp.add_argument(
        "--async",
        dest="run_async",
        action="store_true",
        help="with --spawn, don't wait for the worker (fire-and-forget)",
    )
    from .cli_convergence import add_dry_run_flag

    cp.add_argument(
        "--key",
        dest="idem_key",
        default=None,
        help="[PROC] scoped idempotency key (sets --dedup-key and validates parameter match)",
    )
    add_dry_run_flag(cp)
    return cp

def register_create_commands(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    from .cli_help_examples import CREATE_HELP_EPILOG

    create_parent = _create_args_parent()
    p = sub.add_parser(
        "create",
        parents=[create_parent],
        help="enqueue a task (write a self-contained title + --prompt so a producer sweeping existing tasks can judge duplication)",
        epilog=CREATE_HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.set_defaults(func=_core()._cmd_create)

    p = sub.add_parser(
        "propose",
        parents=[create_parent],
        help="draft an unclaimable 'proposed' task (the propose -> queue lifecycle): like create but always proposed, never claimed or spawned; run 'queue <id>' to make it claimable",
    )
    p.set_defaults(func=_core()._cmd_propose)

    p = sub.add_parser(
        "approve", aliases=["queue"], help="move a proposed task to queued (commit it to binding)"
    )
    p.add_argument("task_id")
    p.set_defaults(func=_core()._simple("approve", "task_id"))

    p = sub.add_parser(
        "producer-fence",
        help="inspect or atomically hand off generation-managed task creation",
    )
    fence_sub = p.add_subparsers(dest="producer_fence_command", required=True)
    fp = fence_sub.add_parser("status", help="inspect one exact repo+source producer scope")
    fp.add_argument(
        "--repo",
        help="canonical repo lane (default: the calling repo)",
    )
    fp.add_argument("--source", required=True)
    fp.set_defaults(func=_core()._cmd_producer_fence)
    fp = fence_sub.add_parser(
        "handoff",
        help="retire generation N and activate N+1 for one selected producer",
    )
    fp.add_argument(
        "--repo",
        help="canonical repo lane (default: the calling repo)",
    )
    fp.add_argument("--source", required=True)
    fp.add_argument("--producer-id", required=True)
    fp.add_argument("--expected-generation", required=True, type=int)
    fp.add_argument(
        "--required-label",
        help="immutable label requirement set on initial scope activation",
    )
    fp.set_defaults(func=_core()._cmd_producer_fence)
