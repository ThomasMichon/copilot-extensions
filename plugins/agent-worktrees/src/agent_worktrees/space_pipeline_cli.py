"""``agent-worktrees space`` composable NDJSON pipelines."""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import dataclasses
import io
import json
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, TextIO

from agent_cli_core import DryRunPlan, OutputFormat, Tier, emit_records, iter_ndjson_stdin
from agent_procutil import no_window_kwargs
from plugin_resolve.git import resolve_git

from . import (
    app_footprint,
    finalize,
    git_ops,
    invocation_project,
    list_cache,
    tracking,
    tracking_lifecycle,
)
from . import config as cfg
from .job_orchestration_cli import (
    JOB_ORCHESTRATION_GUID,
    job_orchestration_enabled,
    wants_structured_error,
)
from .worktrees_projection import read_advisory
from .worktrees_projection_index import ProjectionError, ProjectionUnavailable

_AMBIGUOUS = object()
_DEFAULT_PROBE_TIMEOUT_S = 0.5
_DEFAULT_SWEEP_BUDGET_S = 1.5
_MAX_PROBE_WORKERS = 8
_MAX_PROJECTION_DIRTY_AGE_S = 60.0
_TERMINAL_SESSION_STATES = frozenset({"concluded", "handed-off"})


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


def _probe_checkout_dirty(
    wt_path_str: str, *, timeout: float = _DEFAULT_PROBE_TIMEOUT_S
) -> bool | None:
    """Return ``False`` only on verified clean git status, ``True`` on dirty, ``None`` on error."""
    if not wt_path_str:
        return None
    try:
        wt_path = Path(wt_path_str)
        if not wt_path.is_dir() or not (wt_path / ".git").exists():
            return None
    except OSError:
        return None
    try:
        iso_env = git_ops.repository_identity_env()
        proc = subprocess.run(
            [
                resolve_git(env=iso_env),
                "-C",
                str(wt_path),
                "status",
                "--porcelain",
                "--untracked-files=all",
                "--ignore-submodules=none",
            ],
            env=iso_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            check=False,
            timeout=timeout,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return bool(proc.stdout.strip())


def _record_has_locked_binding(rec: tracking.WorktreeRecord) -> tuple[bool, str]:
    """Cheap record-only active-session/binding check safe to run under ``_RecordLock``."""
    sessions = rec.sessions or []
    live_sessions = [
        s for s in sessions if not s.ended_at and s.state not in _TERMINAL_SESSION_STATES
    ]
    asserted_head = tracking_lifecycle.listing_head_session(rec, {})
    head_sid = asserted_head or (
        (live_sessions[-1] if live_sessions else sessions[-1]).session_id if sessions else ""
    )
    if getattr(rec, "session_backend_opaque", False) or getattr(
        rec, "execution_leg_opaque", False
    ):
        return True, (head_sid or "opaque-execution-leg")
    execution_leg = tracking.derive_execution_leg(rec)
    if execution_leg is not None:
        leg_sid = execution_leg.blob.get("session_id")
        if (
            not head_sid
            and isinstance(leg_sid, str)
            and leg_sid
            and execution_leg.state != "disposed"
        ):
            head_sid = leg_sid
        if execution_leg.state in {"active", "unknown"}:
            return True, (head_sid or str(execution_leg.provider or "execution-leg"))
    if live_sessions:
        return True, head_sid
    for claim in rec.resources:
        if claim.is_live and claim.kind in ("bridge", "session", "codespace", "container"):
            return True, (head_sid or str(claim.ref or ""))
    return False, head_sid


def _record_has_live_agent(rec: tracking.WorktreeRecord) -> tuple[bool, str]:
    locked_live, head_sid = _record_has_locked_binding(rec)
    if locked_live:
        return True, head_sid
    with contextlib.suppress(Exception):
        from . import local_cache_worker
        from . import sessions as sessions_mod

        if rec.worktree_path and local_cache_worker.is_active(rec.worktree_path):
            return True, (head_sid or rec.worktree_id)
        if sessions_mod.worktree_has_live_session(rec):
            return True, (head_sid or rec.worktree_id)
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


def _resolve_effective_project(project: str | None, cwd: Path | None = None) -> str | None:
    if project and project.strip():
        return project.strip()
    active = cfg.active_project()
    if active:
        return active
    eff_cwd = cwd if cwd is not None else invocation_project._safe_cwd()
    anchor = invocation_project._git_toplevel(eff_cwd)
    if anchor is not None:
        try:
            from .front_door_cli import _reverse_lookup_project

            found = _reverse_lookup_project(anchor)
            if found:
                return found
        except Exception:
            pass
    return None


def _resolve_labelled_tracking_dirs(
    project: str | None,
    tracking_dir: str | None,
    extra_dirs: Sequence[str] = (),
    *,
    cwd: Path | None = None,
) -> list[tuple[str, Path]]:
    dirs: list[tuple[str, Path]] = []
    seen: set[Path] = set()
    if tracking_dir:
        lbl, p = _parse_labelled_dir(tracking_dir)
        if p.is_dir():
            dirs.append((lbl, p))
            seen.add(p)
    else:
        eff_proj = _resolve_effective_project(project, cwd)
        try:
            p = cfg.tracking_dir(eff_proj).resolve()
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
    project: str | None,
    tracking_dir: str | None,
    extra_dirs: Sequence[str] = (),
    *,
    cwd: Path | None = None,
) -> list[Path]:
    return [
        p for _, p in _resolve_labelled_tracking_dirs(project, tracking_dir, extra_dirs, cwd=cwd)
    ]


def _effective_record_machine(rec: tracking.WorktreeRecord, t_dir: Path, label: str) -> str:
    if label:
        return label
    explicit = _yaml_explicit_machine(t_dir / f"{rec.worktree_id}.yaml")
    if explicit:
        return explicit
    return rec.machine or rec.execution_machine or "local"


def _dirty_fact_from_published_row(row: Mapping[str, Any]) -> tuple[bool, bool | None]:
    """Extract ``(has_fact, dirty_state)`` from a published projection or list-cache row."""
    state = str(row.get("state") or "").strip().upper()
    present = row.get("checkout_present")
    dirty_raw = row.get("dirty")
    if present is False or state in {"GONE", "UNKNOWN", "ORPHAN", "DEHYDRATED"}:
        return True, None
    if state == "DIRTY" or dirty_raw is True:
        return True, True
    if isinstance(dirty_raw, int) and not isinstance(dirty_raw, bool) and dirty_raw > 0:
        return True, True
    if state in {"COMPLETED", "UNUSED", "WIP"} and (dirty_raw is False or dirty_raw == 0):
        return True, False
    if dirty_raw is False:
        return True, False
    return False, None


def _load_published_dirty_facts(project: str) -> dict[str, bool | None]:
    """Read fresh cached/published dirty facts for ``project`` without spawning Git."""
    facts: dict[str, bool | None] = {}
    if not project:
        return facts
    ttl = list_cache.ttl_seconds()
    if ttl <= 0:
        return facts
    now = time.time()
    max_proj_age = max(ttl, _MAX_PROJECTION_DIRTY_AGE_S)
    try:
        proj_db = app_footprint.projection_path(cfg.install_dir())
        if proj_db.is_file():
            adv = read_advisory(proj_db, project)
            proj_meta = adv.get("projection")
            obs_at = proj_meta.get("observed_at") if isinstance(proj_meta, Mapping) else None
            if (
                isinstance(obs_at, (int, float))
                and not isinstance(obs_at, bool)
                and (now - float(obs_at)) <= max_proj_age
            ):
                for row in adv.get("worktrees", ()):
                    if isinstance(row, Mapping):
                        wid = str(row.get("id") or "").strip()
                        has_fact, val = _dirty_fact_from_published_row(row)
                        if wid and has_fact:
                            facts[wid] = val
    except (ProjectionError, ProjectionUnavailable, OSError, ValueError, TypeError):
        pass

    try:
        cache_dir = list_cache._cache_dir()
        if cache_dir.is_dir():
            for entry in cache_dir.glob("*.json"):
                payload = list_cache.read_fresh(entry.stem, ttl=ttl, now=now)
                if not isinstance(payload, Mapping):
                    continue
                wts = payload.get("worktrees")
                if not isinstance(wts, list):
                    continue
                for row in wts:
                    if not isinstance(row, Mapping):
                        continue
                    if str(row.get("repo") or "").strip() != project:
                        continue
                    wid = str(row.get("id") or "").strip()
                    if not wid or wid in facts:
                        continue
                    has_fact, val = _dirty_fact_from_published_row(row)
                    if has_fact:
                        facts[wid] = val
    except OSError:
        pass
    return facts


def _probe_uncached_checkouts(
    paths_by_key: Mapping[tuple[str, str], str],
    *,
    sweep_budget_s: float = _DEFAULT_SWEEP_BUDGET_S,
    probe_timeout_s: float = _DEFAULT_PROBE_TIMEOUT_S,
) -> dict[tuple[str, str], bool | None]:
    """Probe uncached checkouts concurrently within a strict wall-clock budget."""
    results: dict[tuple[str, str], bool | None] = {k: None for k in paths_by_key}
    probe_targets: list[tuple[tuple[str, str], str]] = []
    for key, wt_path_str in paths_by_key.items():
        if not wt_path_str:
            continue
        try:
            p = Path(wt_path_str)
            if p.is_dir() and (p / ".git").exists():
                probe_targets.append((key, wt_path_str))
        except OSError:
            continue
    if not probe_targets or sweep_budget_s <= 0:
        return results

    workers = min(_MAX_PROBE_WORKERS, len(probe_targets))
    per_call = min(probe_timeout_s, sweep_budget_s)
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
    try:
        fut_to_key = {
            pool.submit(_probe_checkout_dirty, path_str, timeout=per_call): key
            for key, path_str in probe_targets
        }
        done, not_done = concurrent.futures.wait(
            fut_to_key.keys(), timeout=max(0.05, sweep_budget_s)
        )
        for fut in not_done:
            fut.cancel()
        for fut in done:
            key = fut_to_key[fut]
            with contextlib.suppress(Exception):
                results[key] = fut.result()
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return results


def _collect_space_rows(
    t_dirs: Sequence[Path],
    *,
    include_finalized: bool = False,
    sweep_budget_s: float = _DEFAULT_SWEEP_BUDGET_S,
) -> list[dict[str, object]]:
    staged: list[tuple[Path, tracking.WorktreeRecord, str, bool, str]] = []
    published_by_proj: dict[str, dict[str, bool | None]] = {}
    uncached_paths: dict[tuple[str, str], str] = {}

    for t_dir in t_dirs:
        for rec in tracking.list_records(t_dir):
            if not include_finalized and rec.status == "finalized":
                continue
            proj = rec.repo or t_dir.parent.name.lstrip(".")
            if proj not in published_by_proj:
                published_by_proj[proj] = _load_published_dirty_facts(proj)
            live, head_sid = _record_has_live_agent(rec)
            staged.append((t_dir, rec, proj, live, head_sid))
            if rec.worktree_id not in published_by_proj[proj]:
                uncached_paths[(str(t_dir), rec.worktree_id)] = rec.worktree_path

    probed = (
        _probe_uncached_checkouts(uncached_paths, sweep_budget_s=sweep_budget_s)
        if uncached_paths
        else {}
    )
    rows: list[dict[str, object]] = []
    for t_dir, rec, proj, live, head_sid in staged:
        pub = published_by_proj[proj]
        dirty = (
            pub[rec.worktree_id]
            if rec.worktree_id in pub
            else probed.get((str(t_dir), rec.worktree_id))
        )
        row: dict[str, object] = {
            "worktree_id": rec.worktree_id,
            "project": proj,
            "machine": _effective_record_machine(rec, t_dir, ""),
            "status": rec.status,
            "branch": rec.branch,
            "path": rec.worktree_path,
            "dirty": dirty,
            "has_live_session": live,
            "pr_state": _record_pr_state(rec),
            "head_session_id": head_sid,
            "tracking_dir": str(t_dir),
        }
        if dirty is None:
            row["probe_status"] = "unknown"
        rows.append(row)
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
        dirty = row.get("dirty")
        pr_state = str(row.get("pr_state") or "none")
        if dirty is False and pr_state != "open":
            row["disposition"] = "finalize-clean"
        else:
            if dirty is not True and dirty is not False:
                row["probe_status"] = "unknown"
            row["disposition"] = "triage-dirty"
        out.append(row)
    return out


@contextlib.contextmanager
def _scoped_finalize_context(project_name: str, row_tdir: Path) -> Iterator[None]:
    prev_proj = cfg.active_project()
    orig_tdir_fn = cfg.tracking_dir
    orig_pdir_fn = cfg.project_dir

    def _override_tracking_dir(name: str | None = None) -> Path:
        if name is None or name == project_name:
            return row_tdir
        return orig_tdir_fn(name)

    def _override_project_dir(name: str | None = None) -> Path:
        if (name is None or name == project_name) and row_tdir.name == "worktrees":
            return row_tdir.parent
        return orig_pdir_fn(name)

    cfg.set_active_project(project_name or prev_proj)
    need_patch = False
    try:
        need_patch = orig_tdir_fn(project_name).resolve() != row_tdir.resolve()
    except Exception:
        need_patch = True
    if need_patch:
        cfg.tracking_dir = _override_tracking_dir
        cfg.project_dir = _override_project_dir
    try:
        yield
    finally:
        if need_patch:
            cfg.tracking_dir = orig_tdir_fn
            cfg.project_dir = orig_pdir_fn
        cfg.set_active_project(prev_proj)


def _with_real_default_branch(loaded: cfg.Config, rname: str, anchor: Path) -> cfg.Config:
    rcfg = loaded.repos[rname]
    eff_loaded = (
        loaded if loaded.repo_name == rname else dataclasses.replace(loaded, repo_name=rname)
    )
    if rcfg.default_branch != "master":
        return eff_loaded
    remote = rcfg.remote or "origin"
    has_master = (
        git_ops.git(
            "rev-parse", "--verify", "--quiet", f"refs/remotes/{remote}/master",
            cwd=str(anchor), check=False,
        ).returncode == 0
        or git_ops.git(
            "rev-parse", "--verify", "--quiet", "refs/heads/master",
            cwd=str(anchor), check=False,
        ).returncode == 0
    )
    if has_master:
        return eff_loaded
    sym = git_ops.git(
        "symbolic-ref", "--short", f"refs/remotes/{remote}/HEAD", cwd=str(anchor), check=False
    )
    real_db = ""
    if sym.returncode == 0 and "/" in sym.stdout.strip():
        real_db = sym.stdout.strip().split("/", 1)[1]
    else:
        br = git_ops.git("rev-parse", "--abbrev-ref", "HEAD", cwd=str(anchor), check=False)
        if br.returncode == 0 and br.stdout.strip() and br.stdout.strip() != "HEAD":
            real_db = br.stdout.strip()
    if not real_db or real_db == rcfg.default_branch:
        return eff_loaded
    new_repos = dict(eff_loaded.repos)
    new_repos[rname] = dataclasses.replace(rcfg, default_branch=real_db)
    return dataclasses.replace(eff_loaded, repos=new_repos)


def _resolve_finalize_config(
    project_name: str, rec: tracking.WorktreeRecord, row_tdir: Path
) -> cfg.Config:
    del row_tdir
    wt_path = Path(rec.worktree_path).resolve()
    anchor = git_ops.resolve_to_anchor(wt_path)
    resolved_anchor = anchor.resolve()
    try:
        loaded = cfg.load_config(project=project_name or None)
        if Path(loaded.default_repo.anchor).resolve() == resolved_anchor:
            return _with_real_default_branch(loaded, loaded.repo_name, anchor)
        for rname, rcfg in loaded.repos.items():
            if rcfg.anchor and Path(rcfg.anchor).resolve() == resolved_anchor:
                return _with_real_default_branch(loaded, rname, anchor)
    except Exception:
        pass
    default_branch = "main"
    sym = git_ops.git(
        "symbolic-ref", "--short", "refs/remotes/origin/HEAD", cwd=str(anchor), check=False
    )
    if sym.returncode == 0 and "/" in sym.stdout.strip():
        default_branch = sym.stdout.strip().split("/", 1)[1]
    else:
        br = git_ops.git("rev-parse", "--abbrev-ref", "HEAD", cwd=str(anchor), check=False)
        if br.returncode == 0 and br.stdout.strip() and br.stdout.strip() != "HEAD":
            default_branch = br.stdout.strip()
    pr_repo = next((p.repo for p in rec.prs if p.repo), "")
    pr_provider = next((p.provider for p in rec.prs if p.provider), "github")
    eff_name = project_name or rec.repo or anchor.name
    return cfg.Config(
        srcroot=str(anchor.parent),
        machine=rec.execution_machine or rec.machine or cfg.detect_machine(),
        platform=rec.platform or cfg.detect_platform(),
        repo_name=eff_name,
        repos={
            eff_name: cfg.RepoConfig(
                anchor=str(anchor),
                worktree_root=str(wt_path.parent),
                remote="origin",
                default_branch=default_branch,
                pr=cfg.PRConfig(
                    enabled=bool(rec.prs),
                    provider=pr_provider,
                    repository=pr_repo,
                ),
            )
        },
    )


def _assert_inactive_record_guard(locked_rec: tracking.WorktreeRecord | None) -> None:
    if locked_rec is None:
        return
    locked_live, _ = _record_has_locked_binding(locked_rec)
    if locked_live:
        raise RuntimeError("active session or execution binding")


def _finalize_clean_candidate(
    wt_id: str, project_name: str, row_tdir: Path
) -> tuple[str, str]:
    """Validate and finalize one candidate via ``finalize.validate_and_finalize``.

    Returns ``(outcome, reason)`` where ``outcome`` is ``"finalized"``, ``"active"``,
    ``"missing"``, or ``"refused"``.
    """
    yaml_path = row_tdir / f"{wt_id}.yaml"
    if not yaml_path.is_file():
        return "missing", "tracking record missing"
    try:
        rec = tracking.load_record(yaml_path)
    except Exception as exc:
        return "refused", f"unreadable tracking record: {exc}"
    live_now, _ = _record_has_live_agent(rec)
    if live_now:
        return "active", "active session or execution binding"
    fresh_dirty = _probe_checkout_dirty(rec.worktree_path, timeout=2.0)
    if fresh_dirty is True:
        return "refused", "dirty checkout"
    if fresh_dirty is None:
        return "refused", "unknown checkout git state"

    out_buf = io.StringIO()
    err_buf = io.StringIO()
    proj = project_name or rec.repo or row_tdir.parent.name.lstrip(".")
    try:
        with (
            _scoped_finalize_context(proj, row_tdir),
            contextlib.redirect_stdout(out_buf),
            contextlib.redirect_stderr(err_buf),
        ):
            proj_cfg = _resolve_finalize_config(proj, rec, row_tdir)
            ok = finalize.validate_and_finalize(
                wt_id,
                proj_cfg,
                retain_checkout=True,
                record_guard=_assert_inactive_record_guard,
            )
    except Exception as exc:
        if "active session or execution binding" in str(exc):
            return "active", "active session or execution binding"
        return "refused", str(exc) or type(exc).__name__
    if ok:
        return "finalized", ""
    combined = err_buf.getvalue() + "\n" + out_buf.getvalue()
    if "active session or execution binding" in combined:
        return "active", "active session or execution binding"
    err_lines = [ln.strip() for ln in combined.splitlines() if ln.strip()]
    return "refused", (err_lines[-1] if err_lines else "finalize validation refused")


def _verified_record_repo_slugs(
    rec: tracking.WorktreeRecord, configured_slugs_by_project: Mapping[str, str]
) -> set[str]:
    slugs: set[str] = set()
    for pr in rec.prs:
        if pr.repo and "/" in pr.repo.strip():
            slugs.add(pr.repo.strip().casefold())
    for claim in rec.resources:
        if claim.kind == "pr" and "#" in str(claim.ref or ""):
            r_part, _, _ = str(claim.ref).partition("#")
            if "/" in r_part.strip():
                slugs.add(r_part.strip().casefold())
    cfg_slug = configured_slugs_by_project.get(rec.repo or "", "")
    if "/" in cfg_slug:
        slugs.add(cfg_slug.casefold())
    return slugs


def cmd_space_dispatch(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    stdin: TextIO | None = None,
) -> int:
    """Dispatch ``agent-worktrees space <list|at-rest|finalize-batch|join-prs>``."""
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
        t_dirs = _resolve_tracking_dirs(args.project, args.tracking_dir, cwd=cwd)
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
            t_dirs = _resolve_tracking_dirs(args.project, args.tracking_dir, cwd=cwd)
            in_rows = _collect_space_rows(t_dirs)
        partitioned = _classify_at_rest(in_rows, include_active=bool(args.include_active))
        emit_records(
            partitioned,
            fmt=fmt,
            columns=("worktree_id", "project", "disposition", "dirty", "pr_state"),
        )
        return 0

    if args.verb == "finalize-batch":
        t_dirs = _resolve_tracking_dirs(args.project, args.tracking_dir, cwd=cwd)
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
        refused: list[dict[str, str]] = []
        default_tdir = t_dirs[0] if t_dirs else None
        for row in clean_rows:
            wt_id = str(row.get("worktree_id") or "").strip()
            if not wt_id:
                continue
            row_tdir_str = str(row.get("tracking_dir") or "").strip()
            row_tdir = Path(row_tdir_str) if row_tdir_str else default_tdir
            if row_tdir is None:
                dirty_rows.append(wt_id)
                refused.append({"worktree_id": wt_id, "reason": "tracking directory unresolved"})
                continue
            proj_name = str(row.get("project") or args.project or "").strip()
            outcome, reason = _finalize_clean_candidate(wt_id, proj_name, row_tdir)
            if outcome == "finalized":
                finalized_ids.append(wt_id)
            elif outcome == "active":
                active_rows.append(wt_id)
            elif outcome in ("refused", "missing"):
                dirty_rows.append(wt_id)
                refused.append({"worktree_id": wt_id, "reason": reason})

        summary: dict[str, object] = {
            "ok": True,
            "finalized": finalized_ids,
            "triage_dirty": dirty_rows,
            "skipped_active": active_rows,
            "refused": refused,
        }
        print(json.dumps(summary, ensure_ascii=False))
        return 0

    if args.verb == "join-prs":
        fmt = _select_fmt(args.format, bool(args.json))
        labelled_dirs = _resolve_labelled_tracking_dirs(
            args.project, args.tracking_dir, args.extra_tracking_dir, cwd=cwd
        )
        configured_slugs: dict[str, str] = {}
        by_pr_key: dict[tuple[str, int], tuple[tracking.WorktreeRecord, str] | object] = {}
        by_repo_branch: dict[tuple[str, str], tuple[tracking.WorktreeRecord, str] | object] = {}

        def _register_match(
            table: dict[Any, tuple[tracking.WorktreeRecord, str] | object],
            key: Any,
            entry: tuple[tracking.WorktreeRecord, str],
        ) -> None:
            existing = table.get(key)
            if existing is None:
                table[key] = entry
                return
            if existing is _AMBIGUOUS:
                return
            assert isinstance(existing, tuple)
            prev_rec, prev_machine = existing
            if (prev_rec.worktree_id, prev_machine) != (entry[0].worktree_id, entry[1]):
                table[key] = _AMBIGUOUS

        for host_lbl, t_dir in labelled_dirs:
            for rec in tracking.list_records(t_dir):
                proj_key = rec.repo or ""
                if proj_key and proj_key not in configured_slugs:
                    try:
                        pcfg = cfg.load_config(project=proj_key)
                        configured_slugs[proj_key] = (
                            pcfg.default_repo.pr.repository or ""
                        ).strip()
                    except Exception:
                        configured_slugs[proj_key] = ""
                eff_machine = _effective_record_machine(rec, t_dir, host_lbl)
                entry = (rec, eff_machine)
                if rec.branch:
                    for ver_slug in _verified_record_repo_slugs(rec, configured_slugs):
                        _register_match(by_repo_branch, (ver_slug, rec.branch), entry)
                for pr in rec.prs:
                    if isinstance(pr.number, int) and pr.number > 0 and pr.repo:
                        _register_match(by_pr_key, (pr.repo.strip().casefold(), pr.number), entry)
                for claim in rec.resources:
                    if claim.kind == "pr" and "#" in str(claim.ref or ""):
                        r_part, _, n_part = str(claim.ref).partition("#")
                        if r_part and n_part.isdigit():
                            _register_match(
                                by_pr_key, (r_part.strip().casefold(), int(n_part)), entry
                            )

        pr_inputs = list(iter_ndjson_stdin(stream=in_stream)) if args.stdin else []
        joined: list[dict[str, object]] = []
        for item in pr_inputs:
            repo_slug = str(item.get("repo") or "").strip()
            folded_slug = repo_slug.casefold()
            raw_num = item.get("number", item.get("id"))
            if isinstance(raw_num, int) and not isinstance(raw_num, bool):
                pr_num = raw_num
            elif isinstance(raw_num, str) and raw_num.isdigit():
                pr_num = int(raw_num)
            else:
                pr_num = 0
            head_br = str(item.get("head_branch") or item.get("branch") or "").strip()
            candidate: tuple[tracking.WorktreeRecord, str] | object | None = (
                by_pr_key.get((folded_slug, pr_num)) if (folded_slug and pr_num) else None
            )
            if candidate is None and folded_slug and head_br:
                candidate = by_repo_branch.get((folded_slug, head_br))
            if not isinstance(candidate, tuple):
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
            owner, owning_machine = candidate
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
