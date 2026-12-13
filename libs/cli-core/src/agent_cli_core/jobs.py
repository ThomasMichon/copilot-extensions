"""SQLite-WAL outer-job ledger and ``$CE_PARENT_CLAIM_REF`` emergent-artifact tracking."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import secrets
import sqlite3
import subprocess
import sys
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .planes import DryRunPlan, Tier
from .streams import OutputFormat, emit_records

CE_PARENT_CLAIM_REF = "CE_PARENT_CLAIM_REF"
CE_JOB_ID = "CE_JOB_ID"

_CREATE_NO_WINDOW = 0x08000000


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def default_jobs_db_path(*, environ: Mapping[str, str] | None = None) -> Path:
    """Resolve the shared SQLite-WAL job ledger path under durable home."""
    env = os.environ if environ is None else environ
    override = env.get("CE_JOBS_DB_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    durable = env.get("COPILOT_EXTENSIONS_DURABLE_HOME", "").strip()
    if durable:
        base = Path(durable).expanduser()
    else:
        agent_home = env.get("AGENT_HOME", "").strip()
        home = Path(agent_home).expanduser() if agent_home else Path.home()
        base = home / ".copilot-extensions"
    return base / "state" / "jobs.sqlite3"


@dataclass(frozen=True)
class JobArtifact:
    """One emergent artifact produced inside an outer ``job run`` execution."""

    artifact_id: int
    job_id: str
    parent_claim_ref: str
    kind: str
    ref: str
    metadata: dict[str, object]
    created_at: str

    def to_dict(self) -> dict[str, object]:
        return {
            "artifact_id": self.artifact_id,
            "job_id": self.job_id,
            "parent_claim_ref": self.parent_claim_ref,
            "kind": self.kind,
            "ref": self.ref,
            "metadata": dict(self.metadata),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class JobRecord:
    """Durable record of one outer-script job execution."""

    job_id: str
    name: str
    command: tuple[str, ...]
    cwd: str
    parent_claim_ref: str
    status: str
    pid: int | None
    returncode: int | None
    stdout_path: str
    stderr_path: str
    started_at: str
    ended_at: str | None

    def to_dict(self) -> dict[str, object]:
        return {
            "job_id": self.job_id,
            "name": self.name,
            "command": list(self.command),
            "cwd": self.cwd,
            "parent_claim_ref": self.parent_claim_ref,
            "status": self.status,
            "pid": self.pid,
            "returncode": self.returncode,
            "stdout_path": self.stdout_path,
            "stderr_path": self.stderr_path,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
        }


class JobLedger:
    """Concurrent-safe SQLite-WAL ledger for outer-loop scripted jobs and artifacts."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = (db_path or default_jobs_db_path()).resolve()
        self.logs_dir = self.db_path.parent / "job-logs"
        self._init_schema()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    command_json TEXT NOT NULL,
                    cwd TEXT NOT NULL,
                    parent_claim_ref TEXT NOT NULL,
                    status TEXT NOT NULL,
                    pid INTEGER,
                    returncode INTEGER,
                    stdout_path TEXT NOT NULL,
                    stderr_path TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    ended_at TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS job_artifacts (
                    artifact_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    parent_claim_ref TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    ref TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(job_id, kind, ref)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_job_artifacts_job ON job_artifacts(job_id)"
            )

    def record_artifact(
        self,
        job_id: str,
        kind: str,
        ref: str,
        *,
        parent_claim_ref: str = "",
        metadata: Mapping[str, object] | None = None,
    ) -> bool:
        clean_job = job_id.strip()
        clean_kind = kind.strip()
        clean_ref = ref.strip()
        if not clean_job or not clean_kind or not clean_ref:
            return False
        meta_json = json.dumps(dict(metadata or {}), sort_keys=True, ensure_ascii=False)
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO job_artifacts (
                    job_id, parent_claim_ref, kind, ref, metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_job,
                    parent_claim_ref.strip(),
                    clean_kind,
                    clean_ref,
                    meta_json,
                    _utc_now_iso(),
                ),
            )
            return cur.rowcount > 0

    def list_artifacts(
        self,
        *,
        job_id: str | None = None,
        parent_claim_ref: str | None = None,
        kind: str | None = None,
    ) -> list[JobArtifact]:
        clauses: list[str] = []
        params: list[object] = []
        if job_id:
            clauses.append("job_id = ?")
            params.append(job_id)
        if parent_claim_ref:
            clauses.append("parent_claim_ref = ?")
            params.append(parent_claim_ref)
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM job_artifacts {where} ORDER BY artifact_id ASC",
                params,
            ).fetchall()
        out: list[JobArtifact] = []
        for row in rows:
            try:
                parsed_meta = json.loads(str(row["metadata_json"]))
            except ValueError:
                parsed_meta = {}
            out.append(
                JobArtifact(
                    artifact_id=int(row["artifact_id"]),
                    job_id=str(row["job_id"]),
                    parent_claim_ref=str(row["parent_claim_ref"]),
                    kind=str(row["kind"]),
                    ref=str(row["ref"]),
                    metadata=parsed_meta if isinstance(parsed_meta, dict) else {},
                    created_at=str(row["created_at"]),
                )
            )
        return out

    def get_job(self, job_id: str) -> JobRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return self._row_to_job(row) if row is not None else None

    def list_jobs(self, *, limit: int = 50) -> list[JobRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs ORDER BY started_at DESC LIMIT ?", (max(1, limit),)
            ).fetchall()
        return [self._row_to_job(r) for r in rows]

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> JobRecord:
        try:
            raw_cmd = json.loads(str(row["command_json"]))
            cmd = tuple(str(x) for x in raw_cmd) if isinstance(raw_cmd, list) else ()
        except ValueError:
            cmd = ()
        return JobRecord(
            job_id=str(row["job_id"]),
            name=str(row["name"]),
            command=cmd,
            cwd=str(row["cwd"]),
            parent_claim_ref=str(row["parent_claim_ref"]),
            status=str(row["status"]),
            pid=(int(row["pid"]) if row["pid"] is not None else None),
            returncode=(int(row["returncode"]) if row["returncode"] is not None else None),
            stdout_path=str(row["stdout_path"]),
            stderr_path=str(row["stderr_path"]),
            started_at=str(row["started_at"]),
            ended_at=(str(row["ended_at"]) if row["ended_at"] is not None else None),
        )

    def run_command(
        self,
        command: Sequence[str],
        *,
        name: str | None = None,
        parent_claim_ref: str = "",
        cwd: Path | None = None,
        timeout: float | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> tuple[JobRecord, list[JobArtifact]]:
        if not command:
            raise ValueError("job run requires a non-empty command")
        ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        job_id = f"job-{ts}-{secrets.token_hex(4)}"
        job_name = (name or Path(command[0]).stem or "job").strip()
        work_dir = str((cwd or Path.cwd()).resolve())
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        stdout_file = self.logs_dir / f"{job_id}.stdout.log"
        stderr_file = self.logs_dir / f"{job_id}.stderr.log"
        started = _utc_now_iso()

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO jobs (
                    job_id, name, command_json, cwd, parent_claim_ref, status,
                    pid, returncode, stdout_path, stderr_path, started_at, ended_at
                ) VALUES (?, ?, ?, ?, ?, 'running', NULL, NULL, ?, ?, ?, NULL)
                """,
                (
                    job_id,
                    job_name,
                    json.dumps(list(command), ensure_ascii=False),
                    work_dir,
                    parent_claim_ref,
                    str(stdout_file),
                    str(stderr_file),
                    started,
                ),
            )

        child_env = dict(os.environ if environ is None else environ)
        child_env[CE_JOB_ID] = job_id
        child_env["CE_JOBS_DB_FILE"] = str(self.db_path)
        if parent_claim_ref:
            child_env[CE_PARENT_CLAIM_REF] = parent_claim_ref

        status = "failed"
        rc: int | None = None
        pid: int | None = None
        with (
            open(stdout_file, "wb") as out_fh,
            open(stderr_file, "wb") as err_fh,
        ):
            if sys.platform == "win32":
                proc = subprocess.Popen(
                    list(command),
                    cwd=work_dir,
                    env=child_env,
                    stdin=subprocess.DEVNULL,
                    stdout=out_fh,
                    stderr=err_fh,
                    creationflags=_CREATE_NO_WINDOW,
                )
            else:
                proc = subprocess.Popen(
                    list(command),
                    cwd=work_dir,
                    env=child_env,
                    stdin=subprocess.DEVNULL,
                    stdout=out_fh,
                    stderr=err_fh,
                )
            pid = proc.pid
            with self._connect() as conn:
                conn.execute("UPDATE jobs SET pid = ? WHERE job_id = ?", (pid, job_id))
            try:
                rc = proc.wait(timeout=timeout)
                status = "succeeded" if rc == 0 else "failed"
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                rc = 124
                status = "timed_out"

        ended = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET status = ?, returncode = ?, ended_at = ? WHERE job_id = ?",
                (status, rc, ended, job_id),
            )
        final_job = self.get_job(job_id)
        assert final_job is not None
        return final_job, self.list_artifacts(job_id=job_id)

    def collect(self, job_id: str, *, max_bytes: int = 32768) -> dict[str, object]:
        job = self.get_job(job_id)
        if job is None:
            raise KeyError(f"Unknown job_id: {job_id}")

        def _tail_text(path_str: str) -> str:
            p = Path(path_str)
            if not p.is_file():
                return ""
            raw = p.read_bytes()
            if len(raw) > max_bytes:
                raw = raw[-max_bytes:]
            return raw.decode("utf-8", errors="replace")

        return {
            "ok": job.status == "succeeded",
            "job": job.to_dict(),
            "stdout": _tail_text(job.stdout_path),
            "stderr": _tail_text(job.stderr_path),
            "artifacts": [a.to_dict() for a in self.list_artifacts(job_id=job_id)],
        }


def record_emergent_artifact(
    kind: str,
    ref: str,
    *,
    metadata: Mapping[str, object] | None = None,
    environ: Mapping[str, str] | None = None,
    db_path: Path | None = None,
) -> bool:
    """Best-effort hook for child CLIs to register an artifact when ``$CE_JOB_ID`` is active."""
    env = os.environ if environ is None else environ
    job_id = env.get(CE_JOB_ID, "").strip()
    parent_ref = env.get(CE_PARENT_CLAIM_REF, "").strip()
    if not job_id and not parent_ref:
        return False
    effective_job = job_id or f"claim:{parent_ref}"
    try:
        ledger = JobLedger(db_path=db_path or default_jobs_db_path(environ=env))
        return ledger.record_artifact(
            effective_job,
            kind,
            ref,
            parent_claim_ref=parent_ref,
            metadata=metadata,
        )
    except Exception:
        return False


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

    p_run = sub.add_parser("run", help="Run a script/command and capture emergent artifacts")
    p_run.add_argument("--name", help="Logical job name")
    p_run.add_argument("--claim-ref", default="", help="Override CE_PARENT_CLAIM_REF")
    p_run.add_argument("--timeout", type=float, help="Wall-clock timeout in seconds")
    p_run.add_argument("--dry-run", action="store_true", help="Preview job execution plan")
    p_run.add_argument("--json", action="store_true")
    p_run.add_argument("command", nargs=argparse.REMAINDER, help="-- <command...>")

    p_status = sub.add_parser("status", help="Inspect one job or list recent jobs")
    p_status.add_argument("job_id", nargs="?")
    p_status.add_argument("--limit", type=int, default=20)
    p_status.add_argument("--format", choices=("json", "jsonl", "table"))
    p_status.add_argument("--json", action="store_true")

    p_art = sub.add_parser("artifacts", help="List emergent artifacts captured by jobs")
    p_art.add_argument("job_id", nargs="?")
    p_art.add_argument("--kind", help="Filter by artifact kind (worktree, pr, task, session)")
    p_art.add_argument("--format", choices=("json", "jsonl", "table"))
    p_art.add_argument("--json", action="store_true")

    p_col = sub.add_parser("collect", help="Collect job status, bounded logs, and artifacts")
    p_col.add_argument("job_id", help="Target job_id")
    p_col.add_argument("--max-bytes", type=int, default=32768)
    p_col.add_argument("--json", action="store_true")

    p_rec = sub.add_parser("record-artifact", help="Register an emergent artifact into $CE_JOB_ID")
    p_rec.add_argument("--job-id", default="", help="Explicit job_id (defaults to $CE_JOB_ID)")
    p_rec.add_argument("--kind", required=True)
    p_rec.add_argument("--ref", required=True)
    p_rec.add_argument("--meta", default="{}")
    p_rec.add_argument("--json", action="store_true")

    args = parser.parse_args(list(argv))
    ledger = JobLedger(db_path=db_path)

    if args.verb == "run":
        cmd = list(args.command)
        if cmd[:1] == ["--"]:
            cmd = cmd[1:]
        if not cmd:
            print(f"{prog} run: missing command after '--'", file=sys.stderr)
            return 2
        claim_ref = (
            args.claim_ref or os.environ.get(CE_PARENT_CLAIM_REF, "") or default_claim_ref
        ).strip()
        if args.dry_run:
            plan = DryRunPlan(
                action=f"{prog} run",
                tier=Tier.SAFE,
                target=" ".join(cmd),
                steps=(
                    {"step": "insert-job-row", "db": str(ledger.db_path)},
                    {
                        "step": "spawn-command",
                        "command": cmd,
                        "env": {CE_PARENT_CLAIM_REF: claim_ref},
                    },
                ),
            )
            print(json.dumps(plan.to_dict(), indent=2 if not args.json else None))
            return 0
        job_rec, artifacts = ledger.run_command(
            cmd, name=args.name, parent_claim_ref=claim_ref, timeout=args.timeout
        )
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
        items = [a.to_dict() for a in ledger.list_artifacts(job_id=args.job_id, kind=args.kind)]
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
            print(f"Invalid --meta JSON: {exc}", file=sys.stderr)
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

    return 2
