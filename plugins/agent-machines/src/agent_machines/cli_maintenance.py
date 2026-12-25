"""CLI registration for footprint doctor and carrier-backed maintenance queue."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import discover as _discover
from . import footprint_doctor as _doctor
from . import identity as _identity
from . import maintenance_queue as _queue


def _resolve_carrier(explicit: str | None) -> Path:
    raw = explicit or os.environ.get(_queue.CARRIER_ENV)
    if not raw:
        raise _queue.MaintenanceQueueError(
            f"maintenance carrier directory is required (pass --carrier or set {_queue.CARRIER_ENV})"
        )
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise _queue.MaintenanceQueueError("maintenance carrier path must be absolute")
    return path


def _default_state_dir() -> Path:
    suite_env = os.environ.get("COPILOT_EXTENSIONS_HOME")
    suite = Path(suite_env).expanduser() if suite_env else (Path.home() / ".copilot-extensions")
    return suite / "agent-machines" / "maintenance-queue"


def _cmd_doctor_footprint(args: argparse.Namespace) -> int:
    repos: list[Path] = []
    for raw in getattr(args, "repo", None) or []:
        repos.append(Path(raw).expanduser().resolve())
    if not repos:
        try:
            repos = [candidate.path for candidate in _discover.candidate_repos() if candidate.path.is_dir()]
        except Exception:
            repos = []
    report = _doctor.run_footprint_doctor(
        home=Path(args.home).expanduser() if args.home else None,
        suite_root=Path(args.suite_root).expanduser() if args.suite_root else None,
        repos=repos,
    )
    if args.json:
        print(_doctor.format_report_json(report))
    else:
        print(_doctor.format_report(report))
    return 0 if report.ok else 2


def _cmd_queue_enqueue(args: argparse.Namespace) -> int:
    try:
        carrier = _resolve_carrier(args.carrier)
        script_path = Path(args.script).expanduser().resolve()
        if not script_path.is_file():
            raise _queue.MaintenanceQueueError(f"script file not found: {script_path}")
        files: dict[str, bytes] = {script_path.name: script_path.read_bytes()}
        for extra in args.file or []:
            extra_path = Path(extra).expanduser().resolve()
            if not extra_path.is_file():
                raise _queue.MaintenanceQueueError(f"supporting file not found: {extra_path}")
            files[extra_path.name] = extra_path.read_bytes()
        manifest = _queue.enqueue_bundle(
            carrier,
            task_id=args.task_id,
            target_machine=args.machine,
            platform=args.platform,
            entrypoint=script_path.name,
            files=files,
            requires_elevation=bool(args.requires_elevation),
            summary=args.summary or "",
            expires_at=args.expires_at,
        )
    except _queue.MaintenanceQueueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(manifest.to_dict(), indent=2, sort_keys=True))
    else:
        print(f"Enqueued {manifest.task_id} for {manifest.target_machine} ({len(manifest.files)} file(s)).")
    return 0


def _cmd_queue_list(args: argparse.Namespace) -> int:
    try:
        carrier = _resolve_carrier(args.carrier)
        machine = args.machine or _identity.resolve_machine(None).canonical
        bundles = _queue.list_pending_bundles(carrier, machine)
    except _queue.MaintenanceQueueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    entries = []
    for bundle_dir in bundles:
        try:
            manifest = _queue.verify_bundle(bundle_dir, expected_machine=machine)
            entries.append({"task_id": manifest.task_id, "valid": True, "summary": manifest.summary})
        except _queue.MaintenanceQueueError as exc:
            entries.append({"task_id": bundle_dir.name, "valid": False, "error": str(exc)})
    if args.json:
        print(json.dumps({"machine": machine, "pending": entries}, indent=2, sort_keys=True))
    else:
        if not entries:
            print(f"No pending maintenance bundles for {machine}.")
        for item in entries:
            status = "ready" if item["valid"] else f"invalid ({item.get('error')})"
            print(f"  {item['task_id']}: {status}")
    return 0


def _cmd_queue_receipts(args: argparse.Namespace) -> int:
    try:
        carrier = _resolve_carrier(args.carrier)
        machine = args.machine or _identity.resolve_machine(None).canonical
        receipts = _queue.read_receipts(carrier, machine)
    except _queue.MaintenanceQueueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({"machine": machine, "receipts": receipts}, indent=2, sort_keys=True))
    else:
        if not receipts:
            print(f"No maintenance receipts for {machine}.")
        for receipt in receipts:
            print(f"  {receipt.get('task_id')}: {receipt.get('status')} (exit={receipt.get('exit_code')})")
    return 0


def _cmd_maintain(args: argparse.Namespace) -> int:
    try:
        carrier = _resolve_carrier(args.carrier)
        machine = args.machine or _identity.resolve_machine(None).canonical
        state_dir = Path(args.state_dir).expanduser() if args.state_dir else _default_state_dir()
        result = _queue.run_maintain(
            carrier,
            machine=machine,
            platform=_discover.current_platform(),
            state_dir=state_dir,
            apply=bool(args.apply),
            task_filter=args.task,
            reconcile_interrupted=bool(args.reconcile_interrupted),
        )
    except _queue.MaintenanceQueueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        mode = "apply" if result["apply"] else "dry-run"
        print(f"agent-machines maintain ({mode}) for {result['machine']}: {len(result['outcomes'])} item(s)")
        for item in result["outcomes"]:
            print(f"  {item.get('task_id')}: {item.get('status')}")
    return 0 if result["ok"] else 2


def register_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    doc = sub.add_parser(
        "doctor-footprint",
        help="Inspect local-machine footprint and harness-repo config evolution (report-first).",
    )
    doc.add_argument("--home", help="override user home directory")
    doc.add_argument("--suite-root", help="override active suite root directory")
    doc.add_argument("--repo", action="append", help="repository path to inspect (repeatable)")
    doc.add_argument("--json", action="store_true", help="emit JSON")
    doc.set_defaults(func=_cmd_doctor_footprint)

    queue_p = sub.add_parser(
        "queue",
        help="Manage carrier-backed per-machine mechanical maintenance bundles and receipts.",
    )
    queue_sub = queue_p.add_subparsers(dest="queue_command")

    enq = queue_sub.add_parser("enqueue", help="Stage a write-once maintenance bundle for a target machine.")
    enq.add_argument("--carrier", help="absolute carrier root directory")
    enq.add_argument("--task-id", required=True, help="unique write-once task identifier")
    enq.add_argument("--machine", required=True, help="target machine identifier")
    enq.add_argument("--platform", default="any", choices=["windows", "linux", "wsl", "darwin", "any"])
    enq.add_argument("--script", required=True, help="entrypoint script path")
    enq.add_argument("--file", action="append", help="additional supporting file (repeatable)")
    enq.add_argument("--requires-elevation", action="store_true")
    enq.add_argument("--summary", default="")
    enq.add_argument("--expires-at", default=None)
    enq.add_argument("--json", action="store_true")
    enq.set_defaults(func=_cmd_queue_enqueue)

    ls = queue_sub.add_parser("list", help="List pending maintenance bundles for a machine.")
    ls.add_argument("--carrier", help="absolute carrier root directory")
    ls.add_argument("--machine", help="target machine identifier")
    ls.add_argument("--json", action="store_true")
    ls.set_defaults(func=_cmd_queue_list)

    rec = queue_sub.add_parser("receipts", help="Read completed maintenance receipts for a machine.")
    rec.add_argument("--carrier", help="absolute carrier root directory")
    rec.add_argument("--machine", help="target machine identifier")
    rec.add_argument("--json", action="store_true")
    rec.set_defaults(func=_cmd_queue_receipts)

    maint = sub.add_parser(
        "maintain",
        help="Verify and run queued mechanical maintenance bundles for this machine.",
    )
    maint.add_argument("--carrier", help="absolute carrier root directory")
    maint.add_argument("--machine", help="override target machine identifier")
    maint.add_argument("--state-dir", help="override local lock/journal state directory")
    maint.add_argument("--task", help="restrict to one specific task_id")
    mode = maint.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", dest="apply", action="store_false", help="verify and preview only (default)")
    mode.add_argument("--apply", dest="apply", action="store_true", help="execute verified bundles and write receipts")
    maint.add_argument("--reconcile-interrupted", action="store_true", help="explicitly permit re-running an interrupted task")
    maint.add_argument("--json", action="store_true")
    maint.set_defaults(func=_cmd_maintain, apply=False)
