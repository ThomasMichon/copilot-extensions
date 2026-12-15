"""Native launch maintenance submits fixed phases, never caller-supplied argv."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from . import config as cfg
from . import reconcile, services as svc, update_cli, update_stage
from .reconcile_deployment import execution_diagnostic, run_plan_step


def add_parsers(sub: Any) -> None:
    parser = sub.add_parser("launch-update", help="Submit durable native launch maintenance", allow_abbrev=False)
    parser.add_argument("phase", choices=("bootstrap", "reconcile", "staged", "automatic"))
    parser.add_argument("--status", help="Staged acquisition status path")
    parser.add_argument("--detach", action="store_true", help="Return after durable submission")
    parser.add_argument("--auto", action="store_true", help="Automatic launch maintenance; honor the automatic-update hold")
    parser.add_argument(
        "--defer-worktrees", action="store_true",
        help="Leave the Worktrees runtime to the launcher's staged request",
    )
    parser.add_argument("--snapshot", help=argparse.SUPPRESS)
    parser.add_argument("--no-update", action="store_true", help="Skip automatic update acquisition")
    parser.add_argument("--with-reconcile", action="store_true", help="Include automatic reconciliation")


def _staged_snapshot(path: Path) -> tuple[dict[str, Any], str]:
    from ._promoted_payload import effective_repo_context, promoted_marketplace_scope

    content = path.read_bytes()
    if len(content) > 1024 * 1024:
        raise ValueError("Staged status exceeds the protocol limit")
    status = json.loads(content)
    if not isinstance(status, dict) or status.get("stage_done") is not True:
        raise ValueError("Staged acquisition has no complete result")
    for field in ("plugin_dir", "runtime_root"):
        if not isinstance(status.get(field), str) or not Path(status[field]).is_absolute():
            raise ValueError(f"Staged acquisition has an invalid {field}")
    if not isinstance(status.get("plugin_changed"), bool):
        raise ValueError("Staged acquisition has no boolean change decision")
    with promoted_marketplace_scope(
        home=reconcile._home(),
        copilot_home=reconcile._copilot_home(),
        repo_dir=effective_repo_context(),
    ):
        payload, _layout = update_stage.discover_plugin_dir()
        if payload is None or not reconcile._same_path(Path(status.get("plugin_dir", "")), payload):
            raise ValueError("Staged acquisition no longer names the installed payload")
        identity = content + b"\0" + str(payload.resolve()).encode("utf-8")
        identity += b"\0" + update_stage.fingerprint(payload).encode("utf-8")
    return status, hashlib.sha256(identity).hexdigest()


def cmd_launch_update(args: argparse.Namespace) -> int:
    from .update_driver_json_cli import _run_request

    flags = [args.phase]
    if getattr(args, "auto", False):
        flags.append("--auto")
    automatic_options = [
        option for name, option in (
            ("no_update", "--no-update"), ("with_reconcile", "--with-reconcile"),
        ) if getattr(args, name, False)
    ]
    if automatic_options and args.phase != "automatic":
        print("Launch update: automatic options require the automatic phase", file=sys.stderr)
        print(json.dumps({"ok": False, "reason": "invalid-phase-options"}))
        return 2
    if args.phase == "automatic":
        if args.status or args.snapshot or args.defer_worktrees:
            print("Launch update: automatic maintenance derives its own stage", file=sys.stderr)
            print(json.dumps({"ok": False, "reason": "invalid-phase-options"}))
            return 2
        flags += automatic_options
    if args.phase == "staged":
        path = Path(args.status).expanduser().resolve() if args.status else update_stage.status_path()
        try:
            # A replay keeps its original selection; validation happens inside
            # custody so refusal is published as this request's durable result.
            digest = args.snapshot or _staged_snapshot(path)[1]
        except (OSError, ValueError, TypeError) as error:
            print(f"Launch update: {error}", file=sys.stderr)
            print(json.dumps({"ok": False, "reason": "staged-source-invalid", "message": str(error)}))
            return 1
        args.status, args.snapshot = str(path), digest
        flags += ["--status", str(path), "--snapshot", digest]
    elif args.status or args.snapshot:
        print("Launch update: only staged apply accepts acquisition status", file=sys.stderr)
        print(json.dumps({"ok": False, "reason": "invalid-phase-options"}))
        return 2
    if args.defer_worktrees:
        if args.phase != "bootstrap":
            print("Launch update: deferral is only valid for bootstrap", file=sys.stderr)
            print(json.dumps({"ok": False, "reason": "invalid-phase-options"}))
            return 2
        flags.append("--defer-worktrees")
    return _run_request("launch-update", flags, args, _execute)


def _log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _apply(
    update: dict[str, Any], *, staged: bool = False, repo_dir: Path | None = None,
) -> dict[str, Any]:
    from ._promoted_payload import effective_repo_context, promoted_marketplace_scope

    service = update.get("service", "?")
    context_repo = repo_dir if repo_dir is not None else effective_repo_context()
    with promoted_marketplace_scope(
        home=reconcile._home(), copilot_home=reconcile._copilot_home(), repo_dir=context_repo,
    ):
        diagnostic = execution_diagnostic(update, staged=staged)
        if diagnostic:
            _log(f"launch: {service} [{diagnostic['reason']}] {diagnostic['message']}")
            return {"service": service, "ok": False, "returncode": 3, "diagnostic": diagnostic}
        _log(f"launch: {service} starting")
        step_update = {**update, "_staged": True} if staged else update
        runner = getattr(reconcile, "_run_plan_step", run_plan_step)
        code = int(runner(update["argv"], step_update, _log, output_fd=2))
        _log(f"launch: {service} {'done' if code == 0 else 'failed'} (exit {code})")
        return {"service": service, "ok": code == 0, "returncode": code}


def _execute(args: argparse.Namespace) -> int:
    try:
        if args.phase == "automatic":
            return _execute_automatic(args)
        return _execute_phase(args)
    except (OSError, ValueError) as error:
        _log(f"launch: {error}")
        print(json.dumps({"ok": False, "reason": "launch-phase-invalid", "message": str(error)}))
        return 1


def _execute_automatic(args: argparse.Namespace) -> int:
    """Run optional work inside the existing request's custody, never a second queue."""
    from .update_driver_json_cli import _ProtocolBuffer

    results = []
    diagnostics = []

    def run_phase(phase: str, **options: Any) -> int:
        selected = argparse.Namespace(
            phase=phase, status=None, snapshot=None, defer_worktrees=False,
        )
        vars(selected).update(options)
        buffer: Any = _ProtocolBuffer()  # type: ignore[no-untyped-call]
        with redirect_stdout(buffer):
            code = _execute(selected)
        result = json.loads(buffer.getvalue())
        if not isinstance(result, dict):
            raise ValueError("automatic phase did not return one result object")
        results.append({"phase": phase, "returncode": code, "result": result})
        return code

    stage = None
    if not getattr(args, "no_update", False):
        _log("launch: acquiring optional update under execution-driver custody")
        stage = update_stage.stage()
        if stage.get("stage_done") is not True or stage.get("skipped") == "locked":
            raise ValueError("automatic update acquisition did not complete")
        if stage.get("acquisition_ok") is False:
            raise ValueError("automatic update acquisition failed; see updater status")
        if stage.get("runtime_apply_blocked"):
            reason = stage["runtime_apply_blocked"]
            diagnostic = stage.get("runtime_apply_diagnostic")
            diagnostics.append(diagnostic if isinstance(diagnostic, dict) else {
                "service": "agent-worktrees", "phase": "runtime",
                "reason": reason, "message": f"Automatic runtime apply blocked: {reason}",
            })
            _log(f"launch: Worktrees runtime apply blocked: {reason}")
        run_phase(
            "bootstrap",
            defer_worktrees=stage.get("plugin_changed") is True or bool(diagnostics),
        )
    if getattr(args, "with_reconcile", False):
        run_phase("reconcile")
    if (
        stage is not None and stage.get("plugin_changed") is True
        and not stage.get("runtime_apply_blocked")
    ):
        path = update_stage.status_path()
        _current, digest = _staged_snapshot(path)
        run_phase("staged", status=str(path), snapshot=digest)
    result = {"action": "launch-update", "phase": "automatic", "executed": results}
    if diagnostics:
        result["diagnostics"] = diagnostics
    print(json.dumps(result))
    return 1 if diagnostics or any(item["returncode"] for item in results) else 0


def _execute_phase(args: argparse.Namespace) -> int:
    if args.phase == "reconcile":
        args.apply = True
        args.installer_output_fd = 2
        return update_cli.cmd_reconcile_plugins(args)
    from ._promoted_payload import effective_repo_context, promoted_marketplace_scope

    repo_dir = effective_repo_context()
    executed = []
    with promoted_marketplace_scope(
        home=reconcile._home(), copilot_home=reconcile._copilot_home(), repo_dir=repo_dir,
    ):
        if args.phase == "bootstrap":
            plan = update_cli._core_helper("plan_pre_launch", update_cli.plan_pre_launch)()
            for diagnostic in plan.get("diagnostics", []):
                _log(f"launch: [{diagnostic.get('reason')}] {diagnostic.get('message')}")
            if plan.get("action") == "self-update":
                for update in plan.get("updates", []):
                    if args.defer_worktrees and update.get("service") == "agent-worktrees":
                        _log("launch: agent-worktrees deferred to the staged request")
                        continue
                    # Repository bootstrap services do not inherit runtime-only unsets.
                    update.setdefault("unset_environment", [])
                    executed.append(_apply(update, repo_dir=repo_dir))
                remaining = update_cli._core_helper("plan_pre_launch", update_cli.plan_pre_launch)()
                if remaining.get("action") == "self-update":
                    _log("launch: still stale after update; continuing with existing runtime")
        else:
            _prior, stage_path, stage_lock = update_stage.application_status(Path(args.status))
            status, digest = _staged_snapshot(Path(args.status))
            if digest != args.snapshot:
                raise ValueError("Staged source changed after submission; acquire a new result")
            if status.get("runtime_apply_blocked"):
                raise ValueError(f"Staged runtime apply blocked: {status['runtime_apply_blocked']}")
            if status.get("plugin_changed") is True:
                payload, _layout = update_stage.discover_plugin_dir()
                if payload is None:
                    raise ValueError("Staged payload disappeared")
                environment, root = reconcile.runtime_installer_environment(
                    "agent-worktrees", payload, base={},
                )
                if not reconcile._same_path(Path(status.get("runtime_root", "")), root):
                    raise ValueError("Staged runtime installation changed")
                installer = next((
                    payload / "scripts" / name for name in svc._preferred_installer_order()
                    if (payload / "scripts" / name).is_file()
                ), None)
                command = update_cli._build_installer_argv(installer, install_dir=root) if installer else None
                if installer is None or command is None:
                    raise ValueError("Staged payload has no supported installer")
                argv = command[1]
                if installer.suffix == ".ps1":
                    argv.insert(1, "-NoProfile")
                project = cfg.active_project()
                if project:
                    argv += ["-ProjectName" if installer.suffix == ".ps1" else "--project-name", project]
                applied_fingerprint = update_stage.fingerprint(payload)
                executed.append(_apply({
                    "service": "agent-worktrees", "phase": "runtime",
                    "payload_root": str(payload), "runtime_root": str(root),
                    "runtime_freshness": status.get("runtime_freshness"),
                    "environment": environment,
                    "unset_environment": list(reconcile._RUNTIME_ENV_UNSET), "argv": argv,
                }, staged=True, repo_dir=repo_dir))
                if executed[-1]["ok"] and stage_lock is not None:
                    update_stage.acknowledge_applied(
                        status, payload, root, applied_fingerprint, status=stage_path, lock=stage_lock,
                    )
    print(json.dumps({"action": "launch-update", "phase": args.phase, "executed": executed}))
    return 1 if any(not item["ok"] for item in executed) else 0
