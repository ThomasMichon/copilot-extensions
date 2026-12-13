"""``agent-worktrees space`` composable NDJSON pipelines."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TextIO

from agent_cli_core import DryRunPlan, OutputFormat, Tier, emit_records, iter_ndjson_stdin
from agent_procutil import no_window_kwargs

from . import config as cfg
from . import tracking
from .job_orchestration_cli import (
    JOB_ORCHESTRATION_GUID,
    job_orchestration_enabled,
    wants_structured_error,
)


def _select_fmt(
    raw_fmt: str | None, json_flag: bool, default: OutputFormat = "table"
) -> OutputFormat:
    if raw_fmt == "json":
        return "json"
    if raw_fmt == "jsonl":
        return "jsonl"
    if raw_fmt == "table":
        return "table"
    return "json" if json_flag else default


def _checkout_is_dirty(wt_path_str: str) -> bool:
    if not wt_path_str:
        return False
    wt_path = Path(wt_path_str)
    if not wt_path.is_dir() or not (wt_path / ".git").exists():
        return False
    try:
        proc = subprocess.run(
            ["git", "-C", str(wt_path), "status", "--porcelain"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=3.0,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0 and bool(proc.stdout.strip())


def _record_has_live_agent(rec: tracking.WorktreeRecord) -> tuple[bool, str]:
    sessions = rec.sessions or []
    live_sessions = [s for s in sessions if not s.ended_at]
    head_sid = (
        (live_sessions[-1] if live_sessions else sessions[-1]).session_id if sessions else ""
    )
    if live_sessions:
        return True, head_sid
    for claim in rec.resources:
        if claim.is_live and claim.kind in ("bridge", "session", "codespace", "container"):
            return True, (head_sid or str(claim.ref or ""))
    return False, head_sid


def _record_pr_state(rec: tracking.WorktreeRecord) -> str:
    states = {(p.state or "").strip().casefold() for p in rec.prs}
    if "open" in states:
        return "open"
    if "merged" in states:
        return "merged"
    if states:
        return sorted(states)[0]
    return "none"


def _parse_labelled_dir(spec: str) -> tuple[str, Path]:
    if "=" in spec:
        maybe_host, _, rest = spec.partition("=")
        # Avoid splitting Windows drive letters like `C:\...` (`len == 1` followed by `\`).
        if len(maybe_host) > 1 and rest and "/" not in maybe_host and "\\" not in maybe_host:
            return maybe_host.strip(), Path(rest).resolve()
    return "", Path(spec).resolve()


def _yaml_explicit_machine(yaml_path: Path) -> str:
    try:
        for line in yaml_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("machine:"):
                val = line.partition(":")[2].strip().strip("'\"")
                if val:
                    return val
    except OSError:
        pass
    return ""


def _resolve_labelled_tracking_dirs(
    project: str | None, tracking_dir: str | None, extra_dirs: Sequence[str] = ()
) -> list[tuple[str, Path]]:
    dirs: list[tuple[str, Path]] = []
    seen: set[Path] = set()
    if tracking_dir:
        lbl, p = _parse_labelled_dir(tracking_dir)
        if p.is_dir():
            dirs.append((lbl, p))
            seen.add(p)
    else:
        try:
            p = cfg.tracking_dir(project).resolve()
            if p.is_dir():
                dirs.append(("", p))
                seen.add(p)
        except Exception:
            pass
    for extra in extra_dirs:
        lbl, p = _parse_labelled_dir(extra)
        if p.is_dir() and p not in seen:
            dirs.append((lbl, p))
            seen.add(p)
    return dirs


def _resolve_tracking_dirs(
    project: str | None, tracking_dir: str | None, extra_dirs: Sequence[str] = ()
) -> list[Path]:
    return [p for _, p in _resolve_labelled_tracking_dirs(project, tracking_dir, extra_dirs)]


def _effective_record_machine(rec: tracking.WorktreeRecord, t_dir: Path, label: str) -> str:
    if label:
        return label
    explicit = _yaml_explicit_machine(t_dir / f"{rec.worktree_id}.yaml")
    if explicit:
        return explicit
    return rec.machine or rec.execution_machine or "local"


def _collect_space_rows(
    t_dirs: Sequence[Path], *, include_finalized: bool = False
) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for t_dir in t_dirs:
        for rec in tracking.list_records(t_dir):
            if not include_finalized and rec.status == "finalized":
                continue
            live, head_sid = _record_has_live_agent(rec)
            rows.append(
                {
                    "worktree_id": rec.worktree_id,
                    "project": rec.repo or t_dir.parent.name,
                    "machine": _effective_record_machine(rec, t_dir, ""),
                    "status": rec.status,
                    "branch": rec.branch,
                    "path": rec.worktree_path,
                    "dirty": _checkout_is_dirty(rec.worktree_path),
                    "has_live_session": live,
                    "pr_state": _record_pr_state(rec),
                    "head_session_id": head_sid,
                    "tracking_dir": str(t_dir),
                }
            )
    rows.sort(key=lambda r: (str(r["project"]), str(r["worktree_id"])))
    return rows


def _classify_at_rest(
    source_rows: Sequence[Mapping[str, object]], *, include_active: bool = False
) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    for raw in source_rows:
        row = dict(raw)
        if str(row.get("status") or "") == "finalized":
            continue
        if bool(row.get("has_live_session")):
            row["disposition"] = "active-session"
            if include_active:
                out.append(row)
            continue
        dirty = bool(row.get("dirty"))
        pr_state = str(row.get("pr_state") or "none")
        if dirty or pr_state == "open":
            row["disposition"] = "triage-dirty"
        else:
            row["disposition"] = "finalize-clean"
        out.append(row)
    return out


def cmd_space_dispatch(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    stdin: TextIO | None = None,
) -> int:
    """Dispatch ``agent-worktrees space <list|at-rest|finalize-batch|join-prs>``."""
    del cwd
    if not job_orchestration_enabled():
        msg = f"agent-worktrees space is disabled by killswitch {JOB_ORCHESTRATION_GUID}"
        if wants_structured_error(argv):
            print(json.dumps({"ok": False, "error": msg}))
        else:
            print(msg, file=sys.stderr)
        return 2

    parser = argparse.ArgumentParser(prog="agent-worktrees space", allow_abbrev=False)
    sub = parser.add_subparsers(dest="verb", required=True)

    p_list = sub.add_parser("list", allow_abbrev=False, help="Emit structured worktree space rows")
    p_list.add_argument("--project", default=None)
    p_list.add_argument("--tracking-dir", default=None)
    p_list.add_argument("--include-finalized", action="store_true")
    p_list.add_argument("--format", choices=("json", "jsonl", "table"))
    p_list.add_argument("--json", action="store_true")

    p_rest = sub.add_parser(
        "at-rest", allow_abbrev=False, help="Partition inactive clean vs dirty worktrees"
    )
    p_rest.add_argument("--stdin", action="store_true")
    p_rest.add_argument("--project", default=None)
    p_rest.add_argument("--tracking-dir", default=None)
    p_rest.add_argument("--include-active", action="store_true")
    p_rest.add_argument("--format", choices=("json", "jsonl", "table"))
    p_rest.add_argument("--json", action="store_true")

    p_fin = sub.add_parser(
        "finalize-batch", allow_abbrev=False, help="Finalize clean at-rest worktrees safely"
    )
    p_fin.add_argument("--stdin", action="store_true")
    p_fin.add_argument("--project", default=None)
    p_fin.add_argument("--tracking-dir", default=None)
    p_fin.add_argument("--dry-run", action="store_true")
    p_fin.add_argument("--json", action="store_true")

    p_join = sub.add_parser(
        "join-prs",
        allow_abbrev=False,
        help="Join NDJSON open PRs to owning machine/worktree/agent",
    )
    p_join.add_argument("--stdin", action="store_true")
    p_join.add_argument("--project", default=None)
    p_join.add_argument("--tracking-dir", default=None)
    p_join.add_argument("--extra-tracking-dir", action="append", default=[])
    p_join.add_argument("--format", choices=("json", "jsonl", "table"))
    p_join.add_argument("--json", action="store_true")

    args = parser.parse_args(list(argv))
    in_stream = sys.stdin if stdin is None else stdin

    if args.verb == "list":
        fmt = _select_fmt(args.format, bool(args.json))
        t_dirs = _resolve_tracking_dirs(args.project, args.tracking_dir)
        rows = _collect_space_rows(t_dirs, include_finalized=bool(args.include_finalized))
        emit_records(
            rows,
            fmt=fmt,
            columns=("worktree_id", "project", "machine", "status", "dirty", "has_live_session"),
        )
        return 0

    if args.verb == "at-rest":
        fmt = _select_fmt(args.format, bool(args.json))
        in_rows: Sequence[Mapping[str, object]]
        if args.stdin:
            in_rows = list(iter_ndjson_stdin(stream=in_stream))
        else:
            t_dirs = _resolve_tracking_dirs(args.project, args.tracking_dir)
            in_rows = _collect_space_rows(t_dirs)
        partitioned = _classify_at_rest(in_rows, include_active=bool(args.include_active))
        emit_records(
            partitioned,
            fmt=fmt,
            columns=("worktree_id", "project", "disposition", "dirty", "pr_state"),
        )
        return 0

    if args.verb == "finalize-batch":
        t_dirs = _resolve_tracking_dirs(args.project, args.tracking_dir)
        if args.stdin:
            raw_in = list(iter_ndjson_stdin(stream=in_stream))
            candidates = [
                dict(r) if "disposition" in r else _classify_at_rest([r], include_active=True)[0]
                for r in raw_in
                if str(r.get("status") or "") != "finalized"
            ]
        else:
            candidates = _classify_at_rest(
                _collect_space_rows(t_dirs), include_active=True
            )
        clean_rows = [r for r in candidates if r.get("disposition") == "finalize-clean"]
        dirty_rows = [
            str(r.get("worktree_id"))
            for r in candidates
            if r.get("disposition") == "triage-dirty"
        ]
        active_rows = [
            str(r.get("worktree_id"))
            for r in candidates
            if r.get("disposition") == "active-session"
        ]

        if args.dry_run:
            plan = DryRunPlan(
                action="agent-worktrees space finalize-batch",
                tier=Tier.SAFE,
                target=f"{len(clean_rows)} clean worktree(s)",
                steps=tuple(
                    {
                        "step": "finalize-worktree",
                        "worktree_id": str(r.get("worktree_id") or ""),
                        "project": str(r.get("project") or ""),
                    }
                    for r in clean_rows
                ),
            )
            print(json.dumps(plan.to_dict(), indent=2 if not args.json else None))
            return 0

        finalized_ids: list[str] = []
        default_tdir = t_dirs[0] if t_dirs else None
        for row in clean_rows:
            wt_id = str(row.get("worktree_id") or "").strip()
            if not wt_id:
                continue
            row_tdir_str = str(row.get("tracking_dir") or "").strip()
            row_tdir = Path(row_tdir_str) if row_tdir_str else default_tdir
            if row_tdir is None:
                continue
            yaml_path = row_tdir / f"{wt_id}.yaml"
            if not yaml_path.is_file():
                continue
            rec = tracking.load_record(yaml_path)
            live_now, _ = _record_has_live_agent(rec)
            if live_now or _checkout_is_dirty(rec.worktree_path):
                continue
            rec.status = "finalized"
            tracking.save_record(rec, yaml_path)
            finalized_ids.append(wt_id)

        summary = {
            "ok": True,
            "finalized": finalized_ids,
            "triage_dirty": dirty_rows,
            "skipped_active": active_rows,
        }
        print(json.dumps(summary, ensure_ascii=False))
        return 0

    if args.verb == "join-prs":
        fmt = _select_fmt(args.format, bool(args.json))
        labelled_dirs = _resolve_labelled_tracking_dirs(
            args.project, args.tracking_dir, args.extra_tracking_dir
        )
        by_pr_key: dict[tuple[str, int], tuple[tracking.WorktreeRecord, str]] = {}
        by_branch: dict[str, tuple[tracking.WorktreeRecord, str]] = {}
        for host_lbl, t_dir in labelled_dirs:
            for rec in tracking.list_records(t_dir):
                eff_machine = _effective_record_machine(rec, t_dir, host_lbl)
                if rec.branch:
                    by_branch[rec.branch] = (rec, eff_machine)
                for pr in rec.prs:
                    if isinstance(pr.number, int) and pr.number > 0 and pr.repo:
                        by_pr_key[(pr.repo.strip().casefold(), pr.number)] = (rec, eff_machine)
                for claim in rec.resources:
                    if claim.kind == "pr" and "#" in str(claim.ref or ""):
                        r_part, _, n_part = str(claim.ref).partition("#")
                        if r_part and n_part.isdigit():
                            by_pr_key[(r_part.strip().casefold(), int(n_part))] = (
                                rec,
                                eff_machine,
                            )

        pr_inputs = list(iter_ndjson_stdin(stream=in_stream)) if args.stdin else []
        joined: list[dict[str, object]] = []
        for item in pr_inputs:
            repo_slug = str(item.get("repo") or "").strip()
            raw_num = item.get("number", item.get("id"))
            if isinstance(raw_num, int) and not isinstance(raw_num, bool):
                pr_num = raw_num
            elif isinstance(raw_num, str) and raw_num.isdigit():
                pr_num = int(raw_num)
            else:
                pr_num = 0
            head_br = str(item.get("head_branch") or item.get("branch") or "").strip()
            hit = (
                by_pr_key.get((repo_slug.casefold(), pr_num))
                if (repo_slug and pr_num)
                else None
            )
            if hit is None and head_br:
                hit = by_branch.get(head_br)
            if hit is None:
                joined.append(
                    {
                        "repo": repo_slug,
                        "number": pr_num,
                        "owning_machine": "",
                        "worktree_id": "",
                        "head_session_id": "",
                        "agent_liveness": "unattributed",
                    }
                )
                continue
            owner, owning_machine = hit
            is_live, head_sid = _record_has_live_agent(owner)
            joined.append(
                {
                    "repo": repo_slug,
                    "number": pr_num,
                    "owning_machine": owning_machine,
                    "worktree_id": owner.worktree_id,
                    "head_session_id": head_sid,
                    "agent_liveness": "live" if is_live else "dormant",
                }
            )
        emit_records(
            joined,
            fmt=fmt,
            columns=(
                "repo",
                "number",
                "owning_machine",
                "worktree_id",
                "head_session_id",
                "agent_liveness",
            ),
        )
        return 0

    return 2
