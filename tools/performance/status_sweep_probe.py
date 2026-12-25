"""Explicit synthetic measurement of the status monitor's active-project sweep.

Opt-in diagnostic for ``worktrees_producer._publish_active_project``, the
sweep the resident status monitor repeats for its active project. It builds
one isolated fixture under ``--run-dir``: a Git repository with ``N`` linked
worktrees (half with a commit, half unused), ``--extra-refs`` tags packed into
``packed-refs``, tracking records whose owner references form a binary tree
and that carry ``--claims-per-record`` resource claims (large ledger records),
and ``--sessions-per-worktree`` Copilot session directories per worktree,
each with a ``workspace.yaml``. All harness state lives under the run
directory (``AGENT_HOME``, ``COPILOT_HOME``). Inherited Git, agent-worktrees and
installation/cell context variables, host Git configuration and the identity
key are excluded, and the probe refuses to run if project state would resolve
outside the run directory.

Each ``--source`` checkout (default: this one) then runs in a fresh
interpreter that imports that checkout's ``agent_worktrees`` and calls the real
producer ``--sweeps`` times against the same fixture. A stub runtime captures
the published rows instead of publishing them. Each sweep records wall time,
this process's CPU, reaped child (Git) CPU (unavailable on Windows), Git
starts, ``workspace.yaml`` and ``packed-refs`` opens and top-level
``copy.deepcopy`` calls. The display memo clock advances ``--interval``
simulated seconds per sweep. Each sweep's published rows, cold and warm, are
compared with the same sweep of the first source after removing the fields
listed in ``_VOLATILE``, which carry the sweep's own wall-clock time.

Scope: multiplexer status is stubbed confirmed-absent on every platform and the
host process-table orphan scan is stubbed empty; resident IPC, roster
publication and any Picker frame are not exercised.
The fixture is written by this checkout's ``agent_worktrees``. Libraries other
than ``agent_worktrees`` come from the interpreter's environment for every
source.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import json
import logging
import os
import platform
import statistics
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parents[2]
_PROJECT = "sweep-probe"
_PACKAGE = Path("plugins") / "agent-worktrees" / "src"
# Fields stamped with the sweep's own wall-clock time; compared nowhere else.
_VOLATILE = frozenset({"computed_at", "observed_at"})
# Inherited installation context would route project state to a cell or app
# footprint instead of the sandbox, so every variable with these prefixes is dropped.
_INHERITED_CONTEXT = ("GIT_", "AGENT_WORKTREES_", "COPILOT_EXTENSIONS_", "COPILOT_PLUGIN_", "AGENT_RT_")
_UNAVAILABLE = {
    "multiplexer": "mux status is stubbed confirmed-absent; no tmux/psmux server is contacted",
    "orphan_scan": "the host process-table scan for bare Copilot orphans is stubbed empty",
    "publication": "rows are captured by a stub runtime; no resident IPC or Picker frame",
}


def _git(cwd: Path, *args: str, stdin: str | None = None) -> None:
    subprocess.run(["git", *args], cwd=cwd, input=stdin, text=True, check=True,
                   capture_output=True)


def _isolated_env(run_dir: Path) -> dict[str, str]:
    env = {name: value for name, value in os.environ.items()
           if not name.upper().startswith(_INHERITED_CONTEXT)}
    env.update({
        "AGENT_HOME": str(run_dir / "home"),
        "COPILOT_HOME": str(run_dir / "copilot"),
        "AGENT_WORKTREES_IDENTITY_KEY": str(run_dir / "absent-identity.key"),
        "AGENT_WORKTREES_STATUS_MONITOR": "0",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    })
    return env


def _require_sandboxed(project_dir: Path, run_dir: Path) -> None:
    if not project_dir.resolve().is_relative_to(run_dir.resolve()):
        raise SystemExit(f"probe project state resolved to {project_dir}, outside {run_dir}")


def _launched_program(executable: object, args: object) -> str:
    """Name the program in a ``subprocess.Popen`` audit event, lower-cased."""
    target = executable
    if target is None:
        if isinstance(args, (str, bytes)):
            # Windows audits the rendered command line; take its first token.
            line = os.fsdecode(args).lstrip()
            target = line[1:].split('"', 1)[0] if line.startswith('"') else (line.split() or [""])[0]
        elif isinstance(args, (list, tuple)) and args:
            target = args[0]
        else:
            target = args
    if not isinstance(target, (str, bytes, os.PathLike)):
        return ""
    return os.fsdecode(target).replace("\\", "/").rsplit("/", 1)[-1].lower()


class _Omissions(logging.Handler):
    """Counts logged records instead of printing them (large records exceed cache bounds)."""

    def __init__(self) -> None:
        super().__init__()
        self.messages: Counter[str] = Counter()

    def emit(self, record: logging.LogRecord) -> None:
        self.messages[f"{record.levelname}: {record.getMessage()}"] += 1


def _build_fixture(run_dir: Path, options: argparse.Namespace) -> dict[str, Any]:
    sys.path.insert(0, str(ROOT / _PACKAGE))
    from machine_transport import detect_platform, resolve_local_execution_context
    import socket

    from agent_worktrees import config as cfg, tracking
    from agent_worktrees.tracking_claims import ResourceClaim, format_claim_ref
    from agent_worktrees.tracking_lifecycle import create_new_record

    logs = _Omissions()
    logging.getLogger("agent_worktrees").addHandler(logs)
    platform_name = detect_platform()
    machine = resolve_local_execution_context(
        {}, hostname=socket.gethostname(), environment=platform_name,
    ).execution_machine
    anchor = run_dir / "repo" / "anchor"
    trees = run_dir / "repo" / "trees"
    anchor.mkdir(parents=True)
    _git(anchor, "init", "-q", "-b", "main")
    _git(anchor, "config", "user.email", "probe@example.invalid")
    _git(anchor, "config", "user.name", "Probe")
    (anchor / "base.txt").write_text("base\n", encoding="utf-8")
    _git(anchor, "add", "base.txt")
    _git(anchor, "commit", "-q", "-m", "base")
    _git(anchor, "update-ref", "refs/remotes/origin/main", "HEAD")
    project_dir = cfg.project_dir(_PROJECT)
    _require_sandboxed(project_dir, run_dir)
    (project_dir / "worktrees").mkdir(parents=True)
    (project_dir / "config.yaml").write_text(json.dumps({
        "repo_name": _PROJECT, "machine": machine, "platform": platform_name,
        "repos": {_PROJECT: {"anchor": str(anchor), "worktree_root": str(trees),
                             "default_branch": "main"}},
    }), encoding="utf-8")
    state = cfg.copilot_home() / "session-state"
    state.mkdir(parents=True)
    records: list[Any] = []
    for index in range(options.worktrees):
        name = f"wt-{index:03d}"
        path = trees / name
        _git(anchor, "worktree", "add", "-q", "-b", f"worktree/{name}", str(path), "origin/main")
        if index % 2 == 0:
            (path / f"{name}.txt").write_text(f"{name}\n", encoding="utf-8")
            _git(path, "add", f"{name}.txt")
            _git(path, "commit", "-q", "-m", name)
        owner = records[(index - 1) // 2] if index else None
        record = create_new_record(
            name, f"worktree/{name}", str(path), _PROJECT, machine, platform_name,
            project_dir / "worktrees",
            owner_ref=format_claim_ref(machine, _PROJECT, owner.worktree_id) if owner else None,
        )
        entries = []
        for number in range(options.sessions_per_worktree):
            session_id = f"{index:08d}-{number:04d}-4000-8000-000000000000"
            (state / session_id).mkdir()
            (state / session_id / "workspace.yaml").write_text(
                f"id: {session_id}\ncwd: {path}\ngit_root: {path}\nbranch: worktree/{name}\n"
                f"summary: Synthetic session {number} of {name}\nsummary_count: 1\n"
                f"created_at: 2026-01-01T00:{number:02d}:00.000Z\n"
                f"updated_at: 2026-01-01T01:{number:02d}:00.000Z\n",
                encoding="utf-8",
            )
            entries.append(tracking.SessionEntry(session_id, f"2026-01-01T00:{number:02d}:00"))
        record.sessions = entries
        record.resources = [
            ResourceClaim(kind="workdir", ref=f"{name}/claim-{number:05d}")
            for number in range(options.claims_per_record)
        ]
        tracking.save_record(record)
        records.append(record)
    if options.extra_refs:
        _git(anchor, "update-ref", "--stdin", stdin="".join(
            f"create refs/tags/probe/{number:06d} HEAD\n" for number in range(options.extra_refs)
        ))
    _git(anchor, "pack-refs", "--all")
    # Let racily-clean index refreshes finish so later sweeps measure reuse.
    time.sleep(1.1)
    for _ in range(2):
        for record in records:
            _git(Path(record.worktree_path), "status", "--porcelain")
    largest = max((Path(r.yaml_path).stat().st_size for r in records), default=0)
    return {
        "worktrees": options.worktrees,
        "sessions": options.worktrees * options.sessions_per_worktree,
        "claims_per_record": options.claims_per_record,
        "largest_record_bytes": largest,
        "packed_refs_bytes": (anchor / ".git" / "packed-refs").stat().st_size,
        "logged": dict(logs.messages),
    }


def _child_cpu_ns() -> int | None:
    if sys.platform == "win32":
        return None
    import resource

    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return int((usage.ru_utime + usage.ru_stime) * 1e9)


def _normalize(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _normalize(item) for key, item in sorted(value.items())
                if key not in _VOLATILE}
    if isinstance(value, (list, tuple)):
        return [_normalize(item) for item in value]
    return value


def _child(source: Path, run_dir: Path, out: Path, sweeps: int, interval: float) -> int:
    sys.path.insert(0, str(source / _PACKAGE))
    import agent_worktrees
    from agent_worktrees import config as cfg, display_observation_memo as memo
    from agent_worktrees import reclaim, sessions, worktrees_producer as producer
    from agent_worktrees.worktrees_runtime import WorktreesRuntime

    package = Path(agent_worktrees.__file__).resolve()
    if not package.is_relative_to(source.resolve()):
        raise SystemExit(f"agent_worktrees resolved to {package}, not under {source}")
    logs = _Omissions()
    logging.getLogger("agent_worktrees").addHandler(logs)
    _require_sandboxed(cfg.project_dir(_PROJECT), run_dir)

    def absent_mux(worktree_ids: list[str], *, strict: bool = False) -> dict[str, Any]:
        return {wt_id: sessions.MuxInfo(exists=False, clients=0) for wt_id in worktree_ids}

    # Replacing mux_status_many also routes Windows display lookups through it.
    sessions._list_mux_sessions = lambda **_kwargs: {}
    sessions.mux_status_many = absent_mux
    reclaim.bare_orphan_worktree_ids = lambda **_kwargs: set()
    cfg.set_active_project(_PROJECT)
    offset = [0.0]
    memo._clock = lambda: time.monotonic() + offset[0]

    class Refreshes:
        def pending(self, _project: str) -> tuple[()]:
            return ()

        def reject(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def mux_observation_current(self, *_args: Any, **_kwargs: Any) -> bool:
            return True

        def supersede_mux(self, *_args: Any, **_kwargs: Any) -> None:
            pass

    class Runtime:
        refreshes = Refreshes()
        rows: list[Any] = []

        def clock(self) -> float:
            return time.time()

        def active_claimed_worktrees(self, _project: str) -> set[str]:
            return set()

        def publish(self, _project: str, rows: list[Any], **_kwargs: Any) -> None:
            Runtime.rows = rows

        @contextlib.contextmanager
        def refreshing_record(self, *_args: Any, **_kwargs: Any) -> Any:
            yield lambda: None

    counts: Counter[str] = Counter()

    def audit(event: str, args: tuple[Any, ...]) -> None:
        if event == "open" and isinstance(args[0], (str, bytes, os.PathLike)):
            name = os.path.basename(os.fsdecode(args[0]))
            if name in ("workspace.yaml", "packed-refs") and not str(args[1]).startswith(("w", "a")):
                counts[f"{name}_opens"] += 1
        elif event == "subprocess.Popen":
            if _launched_program(args[0], args[1]) in ("git", "git.exe"):
                counts["git_starts"] += 1

    sys.addaudithook(audit)
    real_deepcopy = copy.deepcopy
    depth = [0]

    def counted_deepcopy(value: Any, memo_arg: Any = None, _nil: Any = []) -> Any:  # noqa: B006
        if depth[0] == 0:
            counts["top_level_deepcopies"] += 1
        depth[0] += 1
        try:
            return real_deepcopy(value, memo_arg, _nil)
        finally:
            depth[0] -= 1

    setattr(copy, "deepcopy", counted_deepcopy)
    samples: list[dict[str, Any]] = []
    sweep_rows: list[Any] = []
    for sweep in range(sweeps):
        counts.clear()
        children = _child_cpu_ns()
        cpu = time.process_time_ns()
        started = time.perf_counter_ns()
        runtime = cast(WorktreesRuntime, Runtime())
        published = producer._publish_active_project(runtime, _PROJECT)
        wall_ns = time.perf_counter_ns() - started
        cpu_ns = time.process_time_ns() - cpu
        after = _child_cpu_ns()
        samples.append({
            "sweep": sweep, "phase": "cold" if sweep == 0 else "warm", "rows": published,
            "wall_ms": wall_ns / 1e6, "cpu_ms": cpu_ns / 1e6,
            "child_cpu_ms": None if children is None or after is None else (after - children) / 1e6,
            **counts,
        })
        sweep_rows.append(_normalize(json.loads(json.dumps(
            Runtime.rows, default=lambda item: getattr(item, "__dict__", repr(item))))))
        Runtime.rows = []
        offset[0] += interval
    setattr(copy, "deepcopy", real_deepcopy)
    out.write_text(json.dumps({
        "source": str(source), "package": str(package), "samples": samples,
        "logged": dict(logs.messages), "sweep_rows": sweep_rows,
    }), encoding="utf-8")
    return 0


def _differences(left: Any, right: Any, path: str = "$") -> list[str]:
    if type(left) is not type(right):
        return [path]
    if isinstance(left, dict):
        found = [f"{path}.{key}" for key in sorted(set(left) ^ set(right))]
        for key in sorted(set(left) & set(right)):
            found += _differences(left[key], right[key], f"{path}.{key}")
        return found
    if isinstance(left, list):
        if len(left) != len(right):
            return [f"{path}[len]"]
        return [item for index, pair in enumerate(zip(left, right))
                for item in _differences(*pair, f"{path}[{index}]")]
    return [] if left == right else [path]


def _source_commit(source: Path) -> str | None:
    result = subprocess.run(["git", "-C", str(source), "rev-parse", "HEAD"],
                            capture_output=True, text=True, check=False)
    return result.stdout.strip() or None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--run-dir", type=Path, required=True,
                        help="new directory this probe creates and owns")
    parser.add_argument("--source", type=Path, action="append",
                        help="checkout whose agent_worktrees to measure; repeat to compare "
                             "(default: this checkout). The first is the row reference.")
    parser.add_argument("--worktrees", type=int, default=40)
    parser.add_argument("--sessions-per-worktree", type=int, default=6)
    parser.add_argument("--claims-per-record", type=int, default=400,
                        help="resource claims per record, modelling large ledgers (default: 400)")
    parser.add_argument("--extra-refs", type=int, default=5000,
                        help="tags packed into packed-refs (default: 5000)")
    parser.add_argument("--sweeps", type=int, default=6,
                        help="sweeps per source, the first being cold (default: 6)")
    parser.add_argument("--interval", type=float, default=30.0,
                        help="simulated seconds between sweeps for the display memo")
    parser.add_argument("--child-source", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--child-out", type=Path, help=argparse.SUPPRESS)
    options = parser.parse_args(argv)
    if options.child_source is not None:
        return _child(options.child_source, options.run_dir, options.child_out,
                      options.sweeps, options.interval)
    if options.sweeps < 2 or options.worktrees < 1:
        parser.error("--sweeps must include a warm sweep and --worktrees must be positive")
    run_dir = options.run_dir.resolve()
    run_dir.mkdir(parents=True)
    sources = [path.resolve() for path in (options.source or [ROOT])]
    env = _isolated_env(run_dir)
    os.environ.update(env)
    for name in [name for name in os.environ if name not in env]:
        del os.environ[name]
    fixture = _build_fixture(run_dir, options)
    report: dict[str, Any] = {
        "schema": "status-sweep-probe/1",
        "platform": platform.platform(),
        "python": platform.python_version(),
        "git": subprocess.run(["git", "--version"], capture_output=True, text=True,
                              check=True).stdout.strip(),
        "fixture": fixture, "interval_s": options.interval, "volatile_fields": sorted(_VOLATILE),
        "unavailable": _UNAVAILABLE, "sources": [],
    }
    failed = False
    reference = None
    for number, source in enumerate(sources):
        out = run_dir / f"source-{number}.json"
        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--run-dir", str(run_dir),
             "--sweeps", str(options.sweeps), "--interval", str(options.interval),
             "--child-source", str(source), "--child-out", str(out)],
            env=env, capture_output=True, text=True, check=False,
        )
        entry: dict[str, Any] = {"source": str(source), "commit": _source_commit(source),
                                 "exit": result.returncode}
        if result.returncode != 0:
            entry["stderr"] = result.stderr[-4000:]
            failed = True
            report["sources"].append(entry)
            continue
        child = json.loads(out.read_text(encoding="utf-8"))
        warm = [sample for sample in child["samples"] if sample["phase"] == "warm"]
        entry.update({
            "package": child["package"], "logged": child["logged"], "samples": child["samples"],
            "warm_cpu_ms_median": statistics.median(s["cpu_ms"] for s in warm),
            "warm_wall_ms_median": statistics.median(s["wall_ms"] for s in warm),
        })
        if reference is None:
            reference = child["sweep_rows"]
        else:
            # Corresponding sweeps share the fixture and simulated clock, so each must match.
            diffs = _differences(reference, child["sweep_rows"], "$sweep")
            entry["rows_match_reference"] = not diffs
            entry["row_differences"] = diffs[:20]
            failed = failed or bool(diffs)
        report["sources"].append(entry)
    (run_dir / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"fixture: {fixture['worktrees']} worktrees, {fixture['sessions']} sessions, "
          f"largest record {fixture['largest_record_bytes']} B, "
          f"packed-refs {fixture['packed_refs_bytes']} B")
    print(f"{'source':>8} {'cold cpu ms':>12} {'warm cpu p50':>13} {'warm wall p50':>14} "
          f"{'warm git':>9} {'warm deepcopies':>16} {'warm yaml opens':>16} {'rows match':>11}")
    for number, entry in enumerate(report["sources"]):
        if entry["exit"] != 0:
            print(f"{number:>8} failed (exit {entry['exit']}); see report")
            continue
        warm = [s for s in entry["samples"] if s["phase"] == "warm"]
        print(f"{number:>8} {entry['samples'][0]['cpu_ms']:>12.1f} "
              f"{entry['warm_cpu_ms_median']:>13.1f} {entry['warm_wall_ms_median']:>14.1f} "
              f"{statistics.median(s.get('git_starts', 0) for s in warm):>9} "
              f"{statistics.median(s.get('top_level_deepcopies', 0) for s in warm):>16} "
              f"{statistics.median(s.get('workspace.yaml_opens', 0) for s in warm):>16} "
              f"{str(entry.get('rows_match_reference', 'ref')):>11}")
    print(f"report: {run_dir / 'report.json'}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
