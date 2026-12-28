"""CLI surface for ``job <run|status|artifacts|collect|record-artifact>``."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections.abc import Sequence
from pathlib import Path

from .jobs import (
    CE_JOB_ID,
    CE_PARENT_CLAIM_REF,
    JobLedger,
    default_jobs_db_path,
    record_emergent_artifact,
)
from .planes import DryRunPlan, Tier
from .streams import OutputFormat, emit_records


def _parse_fmt(
    raw_fmt: str | None, json_flag: bool, default: OutputFormat = "table"
) -> OutputFormat:
    if raw_fmt == "json":
        return "json"
    if raw_fmt == "jsonl":
        return "jsonl"
    if raw_fmt == "table":
        return "table"
    return "json" if json_flag else default


def run_job_cli(
    argv: Sequence[str],
    *,
    prog: str = "agent-worktrees job",
    default_claim_ref: str = "",
    db_path: Path | None = None,
) -> int:
    """Execute ``job <run|status|artifacts|collect|record-artifact>``."""
    parser = argparse.ArgumentParser(prog=prog, allow_abbrev=False)
    sub = parser.add_subparsers(dest="verb", required=True)

    p_run = sub.add_parser(
        "run", allow_abbrev=False, help="Run a script/command and capture emergent artifacts"
    )
    p_run.add_argument("--name", help="Logical job name")
    p_run.add_argument("--claim-ref", default="", help="Override CE_PARENT_CLAIM_REF")
    p_run.add_argument(
        "--idempotency-key",
        default="",
        help="Caller-supplied key to deduplicate retries without re-running effects",
    )
    p_run.add_argument("--timeout", type=float, help="Wall-clock timeout in seconds")
    p_run.add_argument("--dry-run", action="store_true", help="Preview job execution plan")
    p_run.add_argument("--json", action="store_true")
    p_run.add_argument("command", nargs=argparse.REMAINDER, help="-- <command...>")

    p_status = sub.add_parser(
        "status", allow_abbrev=False, help="Inspect one job or list recent jobs"
    )
    p_status.add_argument("job_id", nargs="?")
    p_status.add_argument("--limit", type=int, default=20)
    p_status.add_argument("--format", choices=("json", "jsonl", "table"))
    p_status.add_argument("--json", action="store_true")

    p_art = sub.add_parser(
        "artifacts", allow_abbrev=False, help="List emergent artifacts captured by jobs"
    )
    p_art.add_argument("job_id", nargs="?")
    p_art.add_argument("--kind", help="Filter by artifact kind (worktree, pr, task, session)")
    p_art.add_argument("--format", choices=("json", "jsonl", "table"))
    p_art.add_argument("--json", action="store_true")

    p_col = sub.add_parser(
        "collect", allow_abbrev=False, help="Collect job status, bounded logs, and artifacts"
    )
    p_col.add_argument("job_id", help="Target job_id")
    p_col.add_argument("--max-bytes", type=int, default=32768)
    p_col.add_argument("--json", action="store_true")

    p_rec = sub.add_parser(
        "record-artifact",
        allow_abbrev=False,
        help="Register an emergent artifact into $CE_JOB_ID",
    )
    p_rec.add_argument("--job-id", default="", help="Explicit job_id (defaults to $CE_JOB_ID)")
    p_rec.add_argument("--kind", required=True)
    p_rec.add_argument("--ref", required=True)
    p_rec.add_argument("--meta", default="{}")
    p_rec.add_argument("--json", action="store_true")

    args = parser.parse_args(list(argv))
    preview_db = (db_path or default_jobs_db_path()).resolve()

    if args.verb == "run":
        cmd = list(args.command)
        if cmd[:1] == ["--"]:
            cmd = cmd[1:]
        if not cmd:
            if args.json:
                print(
                    json.dumps({"ok": False, "error": f"{prog} run: missing command after '--'"})
                )
            else:
                print(f"{prog} run: missing command after '--'", file=sys.stderr)
            return 2
        claim_ref = (
            args.claim_ref or os.environ.get(CE_PARENT_CLAIM_REF, "") or default_claim_ref
        ).strip()
        idem_key = args.idempotency_key.strip() or None
        if args.dry_run:
            plan = DryRunPlan(
                action=f"{prog} run",
                tier=Tier.SAFE,
                target=" ".join(cmd),
                steps=(
                    {
                        "step": "insert-job-row",
                        "db": str(preview_db),
                        "idempotency_key": idem_key,
                    },
                    {
                        "step": "spawn-command",
                        "command": cmd,
                        "env": {CE_PARENT_CLAIM_REF: claim_ref},
                    },
                ),
            )
            print(json.dumps(plan.to_dict(), indent=2 if not args.json else None))
            return 0
        try:
            ledger = JobLedger(db_path=db_path)
            job_rec, artifacts = ledger.run_command(
                cmd,
                name=args.name,
                parent_claim_ref=claim_ref,
                idempotency_key=idem_key,
                timeout=args.timeout,
            )
        except (OSError, ValueError, sqlite3.Error) as exc:
            if args.json:
                print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            else:
                print(f"{prog} run failed: {exc}", file=sys.stderr)
            return 1
        payload = {
            "ok": job_rec.status == "succeeded",
            "job": job_rec.to_dict(),
            "artifacts": [a.to_dict() for a in artifacts],
        }
        if args.json:
            print(json.dumps(payload, ensure_ascii=False))
        else:
            print(
                f"[{job_rec.status.upper()}] {job_rec.job_id} (rc={job_rec.returncode}, "
                f"artifacts={len(artifacts)})"
            )
        return 0 if job_rec.status == "succeeded" else (job_rec.returncode or 1)

    wants_json = bool(args.json) or getattr(args, "format", None) in ("json", "jsonl")
    try:
        ledger = JobLedger(db_path=db_path)
    except (OSError, ValueError, sqlite3.Error) as exc:
        if wants_json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"{prog} {args.verb} failed: {exc}", file=sys.stderr)
        return 1

    try:
        if args.verb == "status":
            fmt = _parse_fmt(args.format, bool(args.json))
            if args.job_id:
                found = ledger.get_job(args.job_id)
                if found is None:
                    if args.json or fmt in ("json", "jsonl"):
                        print(json.dumps({"ok": False, "error": f"unknown job_id: {args.job_id}"}))
                    else:
                        print(f"Unknown job_id: {args.job_id}", file=sys.stderr)
                    return 1
                if fmt == "json" and args.json and args.format is None:
                    print(json.dumps(found.to_dict(), ensure_ascii=False))
                    return 0
                emit_records(
                    [found.to_dict()],
                    fmt=fmt,
                    columns=("job_id", "name", "status", "returncode", "started_at"),
                )
                return 0
            jobs = [j.to_dict() for j in ledger.list_jobs(limit=args.limit)]
            emit_records(
                jobs, fmt=fmt, columns=("job_id", "name", "status", "returncode", "started_at")
            )
            return 0

        if args.verb == "artifacts":
            fmt = _parse_fmt(args.format, bool(args.json))
            items = [
                a.to_dict() for a in ledger.list_artifacts(job_id=args.job_id, kind=args.kind)
            ]
            emit_records(
                items,
                fmt=fmt,
                columns=("artifact_id", "job_id", "kind", "ref", "parent_claim_ref"),
            )
            return 0

        if args.verb == "collect":
            try:
                bundle = ledger.collect(args.job_id, max_bytes=args.max_bytes)
            except KeyError as exc:
                if args.json:
                    print(json.dumps({"ok": False, "error": str(exc)}))
                else:
                    print(str(exc), file=sys.stderr)
                return 1
            if args.json:
                print(json.dumps(bundle, ensure_ascii=False))
            else:
                job_d = bundle["job"]
                assert isinstance(job_d, dict)
                print(f"Job: {job_d['job_id']} ({job_d['status']}, rc={job_d['returncode']})")
                if bundle["stdout"]:
                    print(f"--- stdout ---\n{bundle['stdout']}", end="")
                if bundle["stderr"]:
                    print(f"--- stderr ---\n{bundle['stderr']}", end="")
            return 0 if bundle["ok"] else 1

        if args.verb == "record-artifact":
            try:
                meta_obj = json.loads(args.meta)
            except ValueError as exc:
                msg = f"Invalid --meta JSON: {exc}"
                if args.json:
                    print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False))
                else:
                    print(msg, file=sys.stderr)
                return 2
            target_job = (args.job_id or os.environ.get(CE_JOB_ID, "")).strip()
            if not target_job:
                ok = record_emergent_artifact(
                    args.kind,
                    args.ref,
                    metadata=meta_obj if isinstance(meta_obj, dict) else {},
                    db_path=db_path,
                )
            else:
                ok = ledger.record_artifact(
                    target_job,
                    args.kind,
                    args.ref,
                    parent_claim_ref=os.environ.get(CE_PARENT_CLAIM_REF, ""),
                    metadata=meta_obj if isinstance(meta_obj, dict) else {},
                )
            if args.json:
                print(json.dumps({"ok": ok, "kind": args.kind, "ref": args.ref}))
            return 0 if ok else 1
    except (OSError, ValueError, sqlite3.Error) as exc:
        if wants_json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"{prog} {args.verb} failed: {exc}", file=sys.stderr)
        return 1

    return 2
