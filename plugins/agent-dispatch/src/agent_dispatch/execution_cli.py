"""Resolve/run/evaluate/charter command bodies extracted from ``__main__.py``."""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path, PosixPath, PureWindowsPath
from typing import Any, cast

from agent_procutil import no_window_kwargs

from .loop_commands import _resolve_cli_module


def _core() -> Any:
    return _resolve_cli_module()


_DETACHED_CLI_ARGS: argparse.Namespace | None = None


def _emit(payload: Any) -> int:
    return cast(int, _core()._emit(payload))


def _wait_command_argv(cmd: tuple[str, ...]) -> list[str]:
    argv = list(cmd)
    if os.name == "nt" and argv and PureWindowsPath(argv[0]).suffix.casefold() == ".ps1":
        shell = shutil.which("pwsh")
        if shell is None:
            root = os.environ.get("SystemRoot", r"C:\Windows")
            try:
                fallback = Path(root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
            except NotImplementedError:
                fallback = PosixPath(root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
            shell = str(fallback) if fallback.is_file() else None
        if shell is None:
            raise FileNotFoundError("PowerShell is required to execute '.ps1' wait commands on Windows")
        return [shell, "-NoProfile", "-NonInteractive", "-File", argv[0], *argv[1:]]
    return argv


def _run_resolution_step(step: Any, *, cwd: str | None = None) -> dict[str, Any]:
    """Execute one non-advisory :class:`ResolutionStep` in the caller's worktree.

    Runs the step's fixed ``argv`` (git only) and returns a bounded result. An
    advisory step is never run here -- the caller reports it as an instruction.
    """
    try:
        proc = subprocess.run(  # noqa: S603 -- fixed git argv from a ResolutionStep
            list(step.argv), cwd=cwd, check=False, capture_output=True, text=True, timeout=120
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"kind": step.kind, "ran": True, "ok": False, "error": str(exc)}
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    return {
        "kind": step.kind,
        "ran": True,
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "output": out[:2000],
        "error": err[:2000] or None,
    }

def _cmd_resolve(args: argparse.Namespace) -> int:
    """Drive THIS worktree to a clean, resolved final state (the enforced
    *drive-the-worktree-to-resolution* invariant). Plans by default; ``--execute``
    performs the (destructive) unwind on the caller's own workspace."""
    from .resolution import ResolutionError, plan_resolution

    try:
        plan = plan_resolution(
            args.outcome, base=args.base, source_ref=args.source, reason=args.reason
        )
    except ResolutionError as exc:
        print(f"agent-dispatch: {exc}", file=sys.stderr)
        return 2

    if not args.execute:
        payload = plan.to_dict()
        payload["executed"] = False
        payload["note"] = (
            "plan only -- re-run with --execute to perform the unwind "
            "(destructive steps discard working-tree state)"
        )
        return _emit(payload)

    results: list[dict[str, Any]] = []
    instructions: list[str] = []
    failed = False
    for step in plan.steps:
        if step.advisory:
            instructions.append(step.description)
            results.append({"kind": step.kind, "ran": False, "advisory": True})
            continue
        res = _core()._run_resolution_step(step)
        results.append(res)
        if not res["ok"]:
            failed = True
            # A failed destructive unwind must not be papered over -- stop so the
            # worker/operator can look, rather than pressing on into a dirtier
            # state.
            if step.destructive:
                break

    payload = plan.to_dict()
    payload.update({"executed": True, "results": results, "instructions": instructions})
    _core()._emit(payload)
    return 1 if failed else 0

def _spawn_detached_waiter(spec: Any) -> dict[str, Any]:
    """Re-exec ``agent-dispatch run`` (without ``--detach``) as a fully detached
    waiter that outlives this process, so the kicking worker can be torn down
    while a cheap OS-level process owns the wait and fires the resume."""
    from . import hibernation
    from .procutil import resolve_own_runtime_python, windowless_daemon_kwargs

    # Never bare `sys.executable` -- see resolve_own_runtime_python's own
    # docstring for the production incident a self-relaunch site trusting the
    # running interpreter instead of the canonically-resolved current-version
    # slot already caused.
    python = resolve_own_runtime_python()
    argv = hibernation.detached_run_argv(
        spec,
        python=python,
    )
    env = dict(os.environ)
    cli_args = _DETACHED_CLI_ARGS
    from .client_authority import client_authority, target_cli_args

    target = cli_args if cli_args is not None else argparse.Namespace()
    argv[3:3] = target_cli_args(target, credentials=False)
    if cli_args is not None:
        authority = client_authority(cli_args)
        if getattr(cli_args, "token", None):
            name = "SHARED_TOKEN" if authority == "central" else "TOKEN"
            env["AGENT_DISPATCH_" + name] = str(cli_args.token)
        if getattr(cli_args, "control_token", None):
            shared = authority == "central" or getattr(cli_args, "shared", False)
            name = "SHARED_CONTROL_TOKEN" if shared else "CONTROL_TOKEN"
            env["AGENT_DISPATCH_" + name] = str(cli_args.control_token)
    # NOT windowless_python()/detached_kwargs(): this waiter runs an
    # operator-supplied blocking ``<cmd>`` (spec.command) as its own child --
    # that inner command is itself usually a console-subsystem program (git,
    # gh, a polling script), so this waiter DOES have a recurring/at-least-one
    # console-subsystem descendant. A DETACHED_PROCESS root has no console for
    # that child to inherit, so it allocates its own fresh, visible Default
    # Terminal window even though the inner `runner()` already requests
    # CREATE_NO_WINDOW for it (confirmed via a live controlled comparison --
    # see docs/patterns/windows-background-process-launch.md and
    # efforts/active/windows-launch-hardening/README.md). Keep the
    # console-subsystem interpreter (`python`, not `pythonw.exe`) and use
    # CREATE_NO_WINDOW so this process's own console stays hidden while still
    # being inheritable by its child.
    proc = subprocess.Popen(  # noqa: S603 -- fixed argv (interpreter + our own module)
        argv,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **windowless_daemon_kwargs(breakaway=True),
    )
    return {"pid": proc.pid, "argv": argv}


def _register_run_waiter(args: argparse.Namespace, spec: Any, handle: dict[str, Any],
                         suspended: dict[str, Any] | None) -> dict[str, Any] | None:
    """Compatibility wrapper retained for re-export/tests.

    Detached waiter registration is now prepared atomically via the coordinator
    before the child process is spawned, so this helper no longer performs any
    live registration work.
    """
    _ = (args, spec, handle, suspended)
    return None


def _rollback_detached_wait(
    args: argparse.Namespace,
    spec: Any,
    suspended: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if not spec.task_id or not suspended or "status" not in suspended:
        return None
    worker_id = suspended.get("worker_id")
    if not worker_id:
        return None
    from . import hibernation_claims

    cancelled = None
    try:
        with _core()._client(args) as c:
            waiter_generation = suspended.get("waiter_generation")
            if waiter_generation is not None:
                cancelled = c.abort_run_waiter(
                    spec.task_id,
                    generation=int(waiter_generation),
                    message="Detached waiter spawn failed before the child armed.",
                    wake=False,
                )
            resumed = c.resume(
                spec.task_id,
                worker_id,
                wake=False,
                reuse_session=True,
                expected_generation=suspended.get("generation"),
                expected_owner_session_id=suspended.get("owner_session_id"),
            )
    except Exception as exc:  # noqa: BLE001 -- degraded rollback
        return {"error": str(exc)}
    claim_key = suspended.get("claim_key")
    claim = (
        hibernation_claims.release_hibernation_claim(str(claim_key))
        if claim_key
        else None
    )
    return {
        "status": resumed.get("status"),
        "claim_released": claim,
        "waiter_cancelled": cancelled,
    }


def _suspend_for_detached_wait(args: argparse.Namespace, spec: Any) -> dict[str, Any] | None:
    """Compatibility wrapper retained for re-export/tests.

    The atomic detached-waiter prepare path now owns suspension + waiter
    preparation together, so this legacy helper is no longer used by `_cmd_run`.
    """
    _ = (args, spec)
    return None

def _cmd_run(args: argparse.Namespace) -> int:
    """Hand a blocking wait to the layer (*hibernate-the-wait*): run ``-- <cmd>``
    to completion, then resume the worktree-affinitied worker via agent-bridge.
    With ``--detach`` the wait runs in a detached process so the worker can be
    torn down (costing nothing) while it waits. When ``--task`` is also given,
    a successful detach atomically suspends that task (see
    :func:`_suspend_for_detached_wait`) so ``started`` never outlives the
    session that was actually doing the work -- closing the gap where a
    worker hibernates but forgets (or never gets to) call ``suspend``
    separately before its session tears down."""
    from . import bridge
    from .hibernation import RunSpec, run_and_resume

    command = getattr(args, "_dashdash_tail", None)
    if command is None:
        command = list(args.command or [])
        if command and command[0] == "--":
            command = command[1:]
    if not command:
        print(
            "agent-dispatch: run needs a command after '--', e.g. "
            "`agent-dispatch run --resume <worktree> -- <blocking-cmd>`",
            file=sys.stderr,
        )
        return 2

    spec = RunSpec(
        command=tuple(command),
        resume_worktree=args.resume,
        task_id=args.task,
        message=args.message,
        waiter_generation=args.waiter_generation,
    )
    release_exclusive = bool(getattr(args, "release_exclusive", False))
    if release_exclusive and not (args.detach and spec.task_id):
        print("agent-dispatch: --release-exclusive requires --detach --task", file=sys.stderr)
        return 2
    delegation = None
    owner_prefix = None
    delegation_reason = "not_requested"
    requested = (getattr(args, "pr_watch_repo", None) or getattr(args, "pr_watch_number", None)
                 or getattr(args, "pr_watch_until", None))
    if requested:
        if not (args.detach and spec.task_id and getattr(args, "pr_watch_repo", None)
                and getattr(args, "pr_watch_number", None)):
            print("agent-dispatch: PR delegation requires --detach --task --pr-watch-repo --pr-watch-number", file=sys.stderr)
            return 2
        from .delegated_waiter_cli import negotiate
        try:
            delegation, owner_prefix, delegation_reason = negotiate(args, spec.command, _core()._client)
        except ValueError as exc:
            print(f"agent-dispatch: {exc}", file=sys.stderr)
            return 2

    if args.detach:
        suspended = None
        waiter = None
        rollback = None
        prepared = None
        if spec.task_id:
            from . import hibernation_claims

            reason = (f"hibernating: PR watch {delegation['repo']}#{delegation['number']}"
                      if delegation else f"hibernating: {' '.join(spec.command)}")
            worker_id = None
            try:
                with _core()._client(args) as c:
                    worker_id = c.get(spec.task_id).get("owner")
            except Exception:  # noqa: BLE001
                worker_id = None
            if not worker_id:
                worker_id = _core()._resolve_owner(args, verb="run --detach")
            if worker_id is None:
                return _emit(
                    {
                        "detached": False,
                        "error": "could not resolve the owning worker for suspend",
                        "claim": None,
                    }
                )
            from . import remote_dispatch

            caller_host = remote_dispatch.local_machine()
            if not caller_host:
                caller_host = worker_id.partition("/")[0] or None
            if not caller_host and spec.resume_worktree:
                caller_host = spec.resume_worktree.partition("/")[0] or None
            if not caller_host:
                return _emit(
                    {
                        "detached": False,
                        "error": "could not resolve the caller host for detached wait recovery",
                        "claim": None,
                    }
                )
            if release_exclusive:
                try:
                    with _core()._client(args) as c:
                        capability = c.health().get("delegated_run_waiters", {})
                except Exception:  # noqa: BLE001 -- an unverified opt-in cannot suspend
                    print("agent-dispatch: could not verify coordinator support for --release-exclusive", file=sys.stderr)
                    return 1
                if not isinstance(capability, dict) or capability.get("release_exclusive") != 1:
                    print("agent-dispatch: coordinator does not support --release-exclusive", file=sys.stderr)
                    return 2
            try:
                with _core()._client(args) as c:
                    prepared = c.prepare_run_waiter(
                        spec.task_id,
                        worker_id=worker_id,
                        host=caller_host,
                        reason=reason,
                        resume_worktree=spec.resume_worktree or "",
                        command=list(spec.command),
                        **({"release_exclusive": True} if release_exclusive else {}),
                        **({"kind": "delegated", "delegation": delegation} if delegation else {}),
                    )
            except Exception as exc:  # noqa: BLE001
                if delegation:
                    try:
                        with _core()._client(args) as c:
                            current = c.delegated_preparation(spec.task_id, delegation["preparation_id"])
                        if current.get("coordinator_id") == delegation["coordinator_id"]:
                            prepared = current.get("waiter")
                    except Exception:  # noqa: BLE001 -- uncertain prepare never spawns another owner
                        pass
                    _core()._emit({
                        "detached": False, "kind": "delegated", "error": "ambiguous_prepare",
                        "waiter": prepared, "recovery": "awaiting_generation_recovery",
                    })
                    return 1
                rollback = (
                    _rollback_detached_wait(args, spec, suspended)
                    if suspended and "status" in suspended
                    else {"error": str(exc), "claim_released": None}
                )
            else:
                suspended = {
                    "status": "suspended",
                    "worker_id": worker_id,
                    "generation": prepared.get("task_generation"),
                    "waiter_generation": prepared.get("generation"),
                    "owner_session_id": prepared.get("owner_session_id"),
                }
                claim_key = hibernation_claims.waiter_claim_key(
                    spec.task_id,
                    int(prepared["generation"]),
                )
                claim = hibernation_claims.add_hibernation_claim(claim_key, note=reason)
                suspended["claim"] = claim
                suspended["claim_key"] = claim_key
                spec = dataclasses.replace(
                    spec,
                    waiter_child=True,
                    waiter_generation=int(prepared["generation"]),
                )
                waiter = prepared
        if spec.task_id and prepared is None:
            return _emit(
                {
                    "detached": False,
                    "resume_worktree": spec.resume_worktree,
                    "command": list(spec.command),
                    "suspended": suspended,
                    "waiter": waiter,
                    "rollback": rollback,
                    "error": "could not prepare the detached waiter transactionally",
                }
            )
        if delegation:
            from .delegated_waiter_cli import activate
            assert prepared is not None and owner_prefix is not None
            report = activate(args, spec, prepared, owner_prefix, _core()._client)
            report["suspended"] = suspended
            _core()._emit(report)
            return 0 if report["detached"] else 1
        try:
            globals()["_DETACHED_CLI_ARGS"] = args
            handle = _core()._spawn_detached_waiter(spec)
        except Exception as exc:  # noqa: BLE001
            if suspended and suspended.get("claim") is not None:
                rollback = _rollback_detached_wait(args, spec, suspended)
            else:
                rollback = {"error": str(exc)}
            return _emit(
                {
                    "detached": False,
                    "resume_worktree": spec.resume_worktree,
                    "command": list(spec.command),
                    "suspended": suspended,
                    "waiter": waiter,
                    "rollback": rollback,
                    "error": f"could not spawn detached waiter: {exc}",
                }
            )
        finally:
            globals()["_DETACHED_CLI_ARGS"] = None
        return _emit(
            {
                "detached": True,
                "resume_worktree": spec.resume_worktree,
                "command": list(spec.command),
                "suspended": suspended,
                "waiter": waiter,
                "rollback": rollback,
                **({"delegation_fallback": delegation_reason} if requested else {}),
                **handle,
            }
        )

    def runner(cmd: tuple[str, ...]) -> int:
        try:
            proc = subprocess.run(  # noqa: S603 -- operator-supplied wait
                _wait_command_argv(cmd), check=False, **no_window_kwargs()
            )
            return proc.returncode
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"agent-dispatch: run: could not execute the wait: {exc}", file=sys.stderr)
            return 127
    if getattr(args, "waiter_child", False) and spec.task_id:
        from . import companion, remote_dispatch
        waiter_generation = spec.waiter_generation
        if waiter_generation is None:
            return _emit(
                {
                    "command": list(spec.command),
                    "returncode": 125,
                    "resume_worktree": spec.resume_worktree,
                    "message": "Detached waiter has no registered generation fence.",
                    "resumed": None,
                    "waiter": {"accepted": False, "waiter": None},
                    "claim_released": None,
                }
            )
        host = remote_dispatch.local_machine()
        start_token = companion.process_start_token(os.getpid())
        if not host or not start_token:
            aborted = None
            try:
                with _core()._client(args) as c:
                    aborted = c.abort_run_waiter(
                        spec.task_id,
                        generation=waiter_generation,
                        message=(
                            "The detached wait could not establish its process identity"
                            " after spawning. Re-check the external state and decide"
                            " whether to run the wait again."
                        ),
                    )
            except Exception:  # noqa: BLE001 -- degraded report only
                aborted = None
            report = {
                "command": list(spec.command),
                "returncode": 125,
                "resume_worktree": spec.resume_worktree,
                "message": "Detached waiter could not resolve its process identity.",
            }
            report["waiter"] = aborted or {"accepted": False, "waiter": None}
            report["resumed"] = None
            report["claim_released"] = None
            return _emit(report)
        with _core()._client(args) as c:
            armed = c.arm_run_waiter(
                spec.task_id,
                generation=waiter_generation,
                pid=os.getpid(),
                host=host,
                start_token=start_token,
            )
        if not armed.get("accepted"):
            aborted = None
            try:
                with _core()._client(args) as c:
                    aborted = c.abort_run_waiter(
                        spec.task_id,
                        generation=waiter_generation,
                        message=(
                            "The detached wait could not arm its coordinator-side"
                            " registration. Re-check the external state and decide"
                            " whether to run the wait again."
                        ),
                    )
            except Exception:  # noqa: BLE001 -- degraded report only
                aborted = None
            return _emit(
                {
                    "command": list(spec.command),
                    "returncode": 125,
                    "resume_worktree": spec.resume_worktree,
                    "message": "Detached waiter could not arm its coordinator-side registration.",
                    "resumed": None,
                    "waiter": aborted or armed,
                    "claim_released": None,
                }
            )
        report = run_and_resume(
            dataclasses.replace(spec, resume_worktree=None),
            runner=runner,
            resumer=lambda *_a: True,
        )
        report["resume_worktree"] = spec.resume_worktree
        with _core()._client(args) as c:
            waiter = c.finish_run_waiter(
                spec.task_id,
                generation=waiter_generation,
                pid=os.getpid(),
                host=host,
                start_token=start_token,
                message=str(report["message"]),
            )
        report["waiter"] = waiter
        report["resumed"] = None
        report["claim_released"] = None
        return _emit(report)

    report = run_and_resume(spec, runner=runner, resumer=bridge.send_nudge)
    if spec.task_id:
        report["claim_released"] = None
    return _emit(report)

def _cmd_evaluate(args: argparse.Namespace) -> int:
    """Feed one task **lifecycle event** through a declarative evaluator and apply
    its decisions (the *evaluator* half of emitters-and-evaluators). The event
    JSON is read from ``--event-file`` or stdin; the coordinator shape is
    ``{"type": "task.submitted", "task": {...}}``."""
    from .producers.evaluator import (
        EvaluatorError,
        evaluate_and_apply,
        load_evaluator,
        load_spec,
    )

    try:
        spec = load_spec(args.spec)
    except (OSError, ValueError, EvaluatorError) as exc:
        print(f"agent-dispatch: cannot read evaluator spec: {exc}", file=sys.stderr)
        return 2
    raw = (
        Path(args.event_file).expanduser().read_text(encoding="utf-8")
        if args.event_file
        else sys.stdin.read()
    )
    try:
        event = json.loads(raw)
    except ValueError as exc:
        print(f"agent-dispatch: event is not valid JSON: {exc}", file=sys.stderr)
        return 2
    try:
        evaluator = load_evaluator(spec, evaluator_ref=args.evaluator_ref)
    except EvaluatorError as exc:
        print(f"agent-dispatch: {exc}", file=sys.stderr)
        return 2

    if args.dry_run:
        report = evaluate_and_apply(
            evaluator, event, creator=lambda *a, **k: {}, repo=args.repo, apply=False
        )
        return _emit(report)

    with _core()._client(args) as c:
        try:
            report = evaluate_and_apply(
                evaluator, event, creator=c.create, repo=args.repo, apply=True
            )
        except EvaluatorError as exc:
            print(f"agent-dispatch: {exc}", file=sys.stderr)
            return 2
    return _emit(report)


def _cmd_verify_submitted(args: argparse.Namespace) -> int:
    """Explicit, scoped re-check for already-submitted verification tasks."""
    with _core()._client(args) as c:
        reports = [
            c.verify_submitted(task_id, evaluator_ref=args.evaluator_ref)
            for task_id in args.task_id
        ]
    return _emit(reports if len(reports) != 1 else reports[0])

def _cmd_charter_show(args: argparse.Namespace) -> int:
    from .worker_charter import charter_text

    try:
        text = charter_text(args.name)
    except KeyError as exc:
        print(f"agent-dispatch: {exc}", file=sys.stderr)
        return 2
    print(text)
    return 0
