"""Explicit cold/warm measurement of roster Git observation with real Git.

Opt-in diagnostic for the resident roster's display memo
(``agent_worktrees.display_observation_memo``). It builds a fresh repository
with ``N`` linked worktrees under ``--run-dir`` and classifies every worktree
once per simulated sweep, first directly (the lifecycle-gate path, with no
display reuse) and then inside a display scope for each requested tier. Each
sweep records monotonic wall time, this process's CPU, reaped child CPU and
the Git processes started.

Scope: this measures the per-worktree Git observation stage only. Session,
multiplexer, configuration and publication work of the full producer, and any
visible Picker frame, are reported as unavailable rather than inferred.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "plugins" / "agent-worktrees" / "src"))

from agent_worktrees import display_observation_memo as memo
from agent_worktrees import git_classification_memo
from agent_worktrees.git_state_types import WorktreeState

_TIERS = {"hot": memo.HOT, "warm": memo.WARM, "dormant": memo.DORMANT}
_TAIL_MINIMUM = {"p95": 20, "p99": 100}
_UNAVAILABLE = {
    "producer_composition": "session, multiplexer, configuration and publication stages are not exercised",
    "visible_frame": "no Picker or roster consumer is attached",
}

_Worktree = tuple[str, Path, WorktreeState]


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


_ACTIVE_COUNTERS: list[_GitStarts] = []
_AUDIT_HOOK_INSTALLED = False


def _count_git_launch(event: str, args: tuple[Any, ...]) -> None:
    if event != "subprocess.Popen" or not _ACTIVE_COUNTERS or len(args) < 2:
        return
    if _launched_program(args[0], args[1]) in {"git", "git.exe"}:
        for counter in _ACTIVE_COUNTERS:
            counter.count += 1


class _GitStarts:
    """Count Git processes this probe starts, whatever wrapper spawns them.

    Counts the ``subprocess.Popen`` audit event, which CPython's subprocess
    module and the caller-owned native Windows launcher both raise, so Git
    launched through either path is counted exactly once.
    """

    def __init__(self) -> None:
        self.count = 0

    def __enter__(self) -> _GitStarts:
        global _AUDIT_HOOK_INSTALLED
        if not _AUDIT_HOOK_INSTALLED:
            sys.addaudithook(_count_git_launch)
            _AUDIT_HOOK_INSTALLED = True
        _ACTIVE_COUNTERS.append(self)
        return self

    def __exit__(self, *_exc: object) -> None:
        _ACTIVE_COUNTERS.remove(self)


def _child_cpu_ns() -> int | None:
    if sys.platform == "win32":
        return None
    import resource

    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return int((usage.ru_utime + usage.ru_stime) * 1_000_000_000)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _fixture(base: Path, count: int) -> list[_Worktree]:
    repo = base / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "probe@example.invalid")
    _git(repo, "config", "user.name", "Probe")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "base.txt")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    worktrees: list[_Worktree] = []
    for index in range(count):
        name = f"wt-{index:03d}"
        path = base / name
        _git(repo, "worktree", "add", "-q", "-b", f"worktree/{name}", str(path), "origin/main")
        expected = WorktreeState.UNUSED
        if index % 2 == 0:
            (path / f"{name}.txt").write_text(f"{name}\n", encoding="utf-8")
            _git(path, "add", f"{name}.txt")
            _git(path, "commit", "-q", "-m", name)
            expected = WorktreeState.WIP
        worktrees.append((name, path, expected))
    return worktrees


def _index_stamps(worktrees: list[_Worktree]) -> list[int]:
    stamps = []
    for _name, path, _expected in worktrees:
        index = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-path", "index"],
            cwd=path, check=True, capture_output=True, text=True,
        ).stdout.strip()
        stamps.append(os.stat(index).st_mtime_ns)
    return stamps


def _settle(worktrees: list[_Worktree]) -> bool:
    """Let index refreshes finish so warm sweeps measure reuse, not racy rewrites.

    Files written in the same second as their index stay "racily clean", and
    each status may rewrite the index, which correctly invalidates display
    reuse. Wait past that window, refresh once, then confirm a further status
    leaves every index untouched.
    """
    time.sleep(1.1)
    for _name, path, _expected in worktrees:
        _git(path, "status", "--porcelain")
    before = _index_stamps(worktrees)
    for _name, path, _expected in worktrees:
        _git(path, "status", "--porcelain")
    return before == _index_stamps(worktrees)


def _summary(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0}
    ordered = sorted(values)

    def quantile(q: float) -> float:
        rank = math.ceil(q * len(ordered))
        return ordered[min(len(ordered), max(1, rank)) - 1]

    return {
        "count": len(ordered),
        "p50": statistics.median(ordered),
        "p95": quantile(0.95),
        "p99": quantile(0.99),
        "max": ordered[-1],
        "quantile_method": "nearest-rank",
        "tail_qualification": {
            name: "sufficient" if len(ordered) >= minimum else "insufficient"
            for name, minimum in _TAIL_MINIMUM.items()
        },
    }


def _series(worktrees: list[_Worktree], tier: memo.Tier | None, sweeps: int,
            interval: float) -> dict[str, Any]:
    memo.clear()
    git_classification_memo.clear()
    offset = [0.0]
    original_clock = memo._clock
    memo._clock = lambda: time.monotonic() + offset[0]
    samples: list[dict[str, Any]] = []
    errors: list[str] = []
    try:
        for sweep in range(sweeps):
            child_before = _child_cpu_ns()
            cpu_before = time.process_time_ns()
            started = time.perf_counter_ns()
            with _GitStarts() as starts:
                for name, path, expected in worktrees:
                    try:
                        if tier is None:
                            info = memo.classifier(name, fetch=False)(
                                str(path), f"worktree/{name}", fetch=False, remote="origin",
                                default_branch="main", active_paths=set(),
                            )
                        else:
                            with memo.display_scope({name: tier}):
                                info = memo.classifier(name, fetch=False)(
                                    str(path), f"worktree/{name}", fetch=False, remote="origin",
                                    default_branch="main", active_paths=set(),
                                )
                    except Exception as exc:  # noqa: BLE001 - reported, never a pass
                        errors.append(f"sweep {sweep} {name}: {type(exc).__name__}: {exc}")
                        continue
                    if info.state is not expected:
                        # An UNKNOWN or otherwise wrong state is incomplete work, not a fast pass.
                        errors.append(
                            f"sweep {sweep} {name}: classified {info.state.value}, "
                            f"expected {expected.value}"
                        )
            wall_ns = time.perf_counter_ns() - started
            cpu_ns = time.process_time_ns() - cpu_before
            child_after = _child_cpu_ns()
            samples.append({
                "sweep": sweep,
                "phase": "cold" if sweep == 0 else "warm",
                "wall_ms": wall_ns / 1e6,
                "cpu_ms": cpu_ns / 1e6,
                "child_cpu_ms": (
                    None if child_before is None or child_after is None
                    else (child_after - child_before) / 1e6
                ),
                "git_starts": starts.count,
            })
            offset[0] += interval
    finally:
        memo._clock = original_clock
    warm = [sample for sample in samples if sample["phase"] == "warm"]
    return {
        "tier": "direct" if tier is None else tier.name,
        "expected_sweeps": sweeps,
        "completed_sweeps": len(samples),
        "errors": errors,
        "cold": samples[0] if samples else None,
        "warm_wall_ms": _summary([sample["wall_ms"] for sample in warm]),
        "warm_cpu_ms": _summary([sample["cpu_ms"] for sample in warm]),
        "warm_child_cpu_ms": (
            "unavailable: reaped child CPU is not reported on this platform"
            if any(sample["child_cpu_ms"] is None for sample in warm)
            else _summary([sample["child_cpu_ms"] for sample in warm])
        ),
        "warm_git_starts": sum(sample["git_starts"] for sample in warm),
        "samples": samples,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--run-dir", type=Path, required=True,
                        help="new directory this probe creates and owns")
    parser.add_argument("--roster-sizes", default="10,40",
                        help="comma-separated worktree counts (default: 10,40)")
    parser.add_argument("--sweeps", type=int, default=21,
                        help="sweeps per series, the first being cold (default: 21)")
    parser.add_argument("--interval", type=float, default=30.0,
                        help="simulated seconds between sweeps for the display memo (default: 30)")
    parser.add_argument("--tiers", default="warm,hot,dormant",
                        help="display tiers to compare with the direct path")
    options = parser.parse_args(argv)
    # Git resolves relative worktree paths from the fixture repository, not this cwd.
    options.run_dir = options.run_dir.resolve()
    if options.sweeps < 2:
        parser.error("--sweeps must include at least one warm sweep")
    sizes = [int(size) for size in options.roster_sizes.split(",") if size]
    tiers = [_TIERS[name] for name in options.tiers.split(",") if name]
    options.run_dir.mkdir(parents=True)
    for name in [name for name in os.environ if name.upper().startswith("GIT_")]:
        del os.environ[name]
    os.environ["GIT_CONFIG_GLOBAL"] = os.devnull
    os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
    git_version = subprocess.run(
        ["git", "--version"], capture_output=True, text=True, check=True,
    ).stdout.strip()
    source = subprocess.run(
        ["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True, check=False,
    ).stdout.strip() or None
    report: dict[str, Any] = {
        "schema": "roster-observation-probe/1",
        "platform": platform.platform(),
        "python": platform.python_version(),
        "git": git_version,
        "source_commit": source,
        "interval_s": options.interval,
        "clock_note": (
            "the display memo uses a simulated clock advanced by --interval per sweep; "
            "the classification memo keeps real monotonic time"
        ),
        "unavailable": _UNAVAILABLE,
        "rosters": [],
    }
    for size in sizes:
        worktrees = _fixture(options.run_dir / f"roster-{size}", size)
        settled = _settle(worktrees)
        series = [_series(worktrees, tier, options.sweeps, options.interval)
                  for tier in [None, *tiers]]
        report["rosters"].append({"worktrees": size, "index_settled": settled, "series": series})
    (options.run_dir / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"{'size':>5} {'tier':>8} {'cold ms':>9} {'cold git':>9} "
          f"{'warm p50 ms':>12} {'warm p95 ms':>12} {'warm git/sweep':>15} {'errors':>7}")
    for roster in report["rosters"]:
        for result in roster["series"]:
            cold = result["cold"] or {}
            warm_sweeps = max(1, result["completed_sweeps"] - 1)
            wall = result["warm_wall_ms"]
            print(f"{roster['worktrees']:>5} {result['tier']:>8} {cold.get('wall_ms', 0):>9.1f} "
                  f"{cold.get('git_starts', 0):>9} {wall.get('p50', 0):>12.2f} "
                  f"{wall.get('p95', 0):>12.2f} {result['warm_git_starts'] / warm_sweeps:>15.2f} "
                  f"{len(result['errors']):>7}")
    print(f"report: {options.run_dir / 'report.json'}")
    return 1 if any(result["errors"] for roster in report["rosters"] for result in roster["series"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
