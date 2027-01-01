"""Reproducible cold/warm startup benchmark for shipped installation-context launchers.

Compares direct launches from ``main-marketplace`` with and without a standing user
settings stamp, both outside and inside a git checkout, for both the Python
(``installation_context.py resolve``) and Bash (``installation-context.sh resolve``)
shipped entrypoints, recording wall-clock timings, child-process counts, and any
unavailable host measurements.

Not part of the regular pytest suite (no ``test_`` prefix) -- run directly:

    uv run --no-project --python 3.13 python libs/installation-context/tests/bench_stamped_mirror_startup.py
"""
from __future__ import annotations

import json
import os
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

LIB = Path(__file__).resolve().parent.parent
REPO = LIB.parent.parent
COMMIT = "a" * 40


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _find_bash() -> str | None:
    if os.name != "nt":
        return shutil.which("bash")
    candidates = [
        Path(r"C:\Program Files\Git\bin\bash.exe"),
        Path(r"C:\Program Files\Git\usr\bin\bash.exe"),
    ]
    found = shutil.which("bash")
    if found:
        candidates.insert(0, Path(found))
    for cand in candidates:
        if not cand.is_file():
            continue
        res = subprocess.run(
            [str(cand), "--noprofile", "--norc", "-c", "printf '%s' \"$BASH_VERSION\""],
            capture_output=True, text=True, check=False, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if res.returncode == 0 and res.stdout.strip():
            return str(cand)
    return None


def _to_sh(bash: str, p: Path) -> str:
    if os.name != "nt":
        return str(p.resolve())
    return subprocess.run(
        [bash, "--noprofile", "--norc", "-c", 'cygpath -u -- "$1"', "_", str(p.resolve())],
        capture_output=True, text=True, encoding="utf-8", check=True, timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def _seed_fixture(root: Path, *, stamped: bool, with_checkout: bool) -> dict[str, Any]:
    home = root / "home"
    copilot = home / ".copilot"
    durable = home / ".copilot-extensions"
    main_mp = durable / "main-marketplace"
    payload = main_mp / "plugins" / "agent-worktrees"
    payload.mkdir(parents=True, exist_ok=True)
    (payload / "plugin.json").write_text(json.dumps({"name": "agent-worktrees", "version": "1.0.0"}), encoding="utf-8")
    _write_json(
        main_mp / ".github" / "plugin" / "marketplace.json",
        {"name": "copilot-extensions", "plugins": [{"name": "agent-worktrees", "source": "./plugins/agent-worktrees"}]},
    )
    _write_json(
        main_mp / ".github" / "release-pipeline-state.json",
        {"schema": "copilot-extensions.release-pipeline-state", "version": 1, "last_promotion": {"dev_head": COMMIT}},
    )
    (durable / "install-footprint").write_text("new\n", encoding="utf-8")
    copilot.mkdir(parents=True, exist_ok=True)
    if stamped:
        stamp_def = {"source": {"source": "directory", "path": main_mp.as_posix()}}
        sp = copilot / "settings.json"
        _write_json(sp, {"extraKnownMarketplaces": {"copilot-extensions": stamp_def}})
        sp_key = os.path.normcase(os.path.normpath(os.path.abspath(str(sp))))
        _write_json(
            durable / "agent-worktrees" / "promoted-user-marketplace.json",
            {
                "schema": "copilot-extensions.promoted-user-marketplace",
                "version": 1,
                "entries": {
                    sp_key: {
                        "settings_path": str(sp), "had_prior": False, "prior_value": None,
                        "stamped_value": stamp_def, "pending": False,
                    },
                },
            },
        )
    project: Path | None = None
    if with_checkout:
        project = root / "checkout"
        _write_json(
            project / ".github" / "copilot" / "settings.json",
            {
                "extraKnownMarketplaces": {
                    "copilot-extensions": {"source": {"source": "git", "url": "https://github.com/ThomasMichon/copilot-extensions.git"}},
                },
            },
        )
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith("COPILOT_EXTENSIONS_") and k != "COPILOT_PLUGIN_ROOT"
    }
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    return {"payload": payload, "copilot": copilot, "durable": durable, "project": project, "env": env}


def _make_counting_path_shim(bash: str, shim_dir: Path, log_file: Path) -> str:
    """Create transparent PATH wrappers to count exact external child processes spawned by Bash."""
    shim_dir.mkdir(parents=True, exist_ok=True)
    tools = [
        "awk", "head", "wc", "tr", "od", "sha256sum", "shasum", "openssl",
        "stat", "dirname", "basename", "realpath", "readlink", "cygpath", "uname", "sort", "find", "mktemp", "cat",
    ]
    log_sh = _to_sh(bash, log_file)
    for name in tools:
        real = subprocess.run(
            [bash, "--noprofile", "--norc", "-c", f'command -v {name} 2>/dev/null || true'],
            capture_output=True, text=True, check=False, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout.strip()
        if not real or not real.startswith("/"):
            continue
        wrapper = shim_dir / name
        wrapper.write_text(
            f'#!/bin/sh\nprintf "%s\\n" "{name}" >> "{log_sh}"\nexec "{real}" "$@"\n',
            encoding="utf-8", newline="\n",
        )
        try:
            wrapper.chmod(0o755)
        except OSError:
            pass
    return _to_sh(bash, shim_dir)


def _measure_python(fx: dict[str, Any], *, warm_runs: int, subcommand: str = "resolve") -> dict[str, Any]:
    cmd = [
        sys.executable, str(LIB / "installation_context.py"), subcommand,
        "--payload-root", str(fx["payload"]),
        "--plugin-id", "agent-worktrees",
        "--copilot-home", str(fx["copilot"]),
        "--durable-home", str(fx["durable"]),
    ]
    if subcommand == "status":
        cmd.extend(["--legacy-root", str(Path(fx["env"]["HOME"]) / ".agent-worktrees")])
    if fx["project"] is not None:
        cmd.extend(["--project-root", str(fx["project"])])
    t0 = time.perf_counter()
    res0 = subprocess.run(
        cmd, env=fx["env"], capture_output=True, text=True, encoding="utf-8", check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    cold_ms = (time.perf_counter() - t0) * 1000.0
    warm_ms: list[float] = []
    for _ in range(warm_runs):
        t = time.perf_counter()
        subprocess.run(
            cmd, env=fx["env"], capture_output=True, text=True, encoding="utf-8", check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        warm_ms.append((time.perf_counter() - t) * 1000.0)
    # Verify in-process child process count (subprocess.Popen invocations).
    sys.path.insert(0, str(LIB))
    import installation_context as ic  # noqa: PLC0415

    ic_mod: Any = ic
    popen_calls = 0
    orig_popen = subprocess.Popen

    def _counting_popen(*a: Any, **kw: Any) -> Any:
        nonlocal popen_calls
        popen_calls += 1
        return orig_popen(*a, **kw)

    setattr(subprocess, "Popen", _counting_popen)
    try:
        if subcommand == "status":
            ic_mod.resolve_installation_mode(
                payload_root=fx["payload"], plugin_id="agent-worktrees",
                legacy_root=Path(fx["env"]["HOME"]) / ".agent-worktrees",
                copilot_home=fx["copilot"], durable_home=fx["durable"],
                project_root=fx["project"], environment=fx["env"],
            )
        else:
            ic_mod.resolve_payload_source(
                payload_root=fx["payload"], plugin_id="agent-worktrees",
                copilot_home=fx["copilot"], durable_home=fx["durable"],
                project_root=fx["project"], environment=fx["env"],
            )
    finally:
        setattr(subprocess, "Popen", orig_popen)
    doc = json.loads(res0.stdout)
    out: dict[str, Any] = {
        "cold_ms": round(cold_ms, 2),
        "warm_median_ms": round(statistics.median(warm_ms), 2),
        "warm_min_ms": round(min(warm_ms), 2),
        "warm_max_ms": round(max(warm_ms), 2),
        "child_processes": popen_calls,
    }
    if isinstance(doc.get("source"), dict) and "canonical" in doc["source"]:
        out["resolved_canonical"] = doc["source"]["canonical"]
    elif "status" in doc:
        out["status"] = doc["status"]
    return out


def _measure_bash(
    bash: str, fx: dict[str, Any], *, warm_runs: int, work_dir: Path, subcommand: str = "resolve",
) -> dict[str, Any]:
    sh_env = dict(fx["env"])
    if os.name == "nt":
        sh_env["HOME"] = _to_sh(bash, Path(fx["env"]["HOME"]))
    if subcommand == "status":
        sh_env["COPILOT_HOME"] = _to_sh(bash, fx["copilot"])
        cmd = [
            bash, _to_sh(bash, LIB / "installation-context.sh"), "status",
            "--payload-root", _to_sh(bash, fx["payload"]),
            "--plugin-id", "agent-worktrees",
            "--legacy-root", _to_sh(bash, Path(fx["env"]["HOME"]) / ".agent-worktrees"),
            "--durable-home", _to_sh(bash, fx["durable"]),
        ]
    else:
        cmd = [
            bash, _to_sh(bash, LIB / "installation-context.sh"), subcommand,
            "--payload-root", _to_sh(bash, fx["payload"]),
            "--plugin-id", "agent-worktrees",
            "--copilot-home", _to_sh(bash, fx["copilot"]),
            "--durable-home", _to_sh(bash, fx["durable"]),
        ]
    if fx["project"] is not None:
        cmd.extend(["--project-root", _to_sh(bash, fx["project"])])
    t0 = time.perf_counter()
    res0 = subprocess.run(
        cmd, env=sh_env, capture_output=True, text=True, encoding="utf-8", check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    cold_ms = (time.perf_counter() - t0) * 1000.0
    warm_ms: list[float] = []
    for _ in range(warm_runs):
        t = time.perf_counter()
        subprocess.run(
            cmd, env=sh_env, capture_output=True, text=True, encoding="utf-8", check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        warm_ms.append((time.perf_counter() - t) * 1000.0)

    # Count external child processes via transparent PATH shim (separate run so shim overhead does not bias timings).
    shim_dir = work_dir / "shim"
    log_file = work_dir / "children.log"
    shim_sh = _make_counting_path_shim(bash, shim_dir, log_file)
    count_cmd = [
        bash, "--noprofile", "--norc", "-c",
        'export PATH="$1:$PATH"; shift; exec bash "$@"',
        "_", shim_sh, *cmd[1:],
    ]
    subprocess.run(
        count_cmd, env=sh_env, capture_output=True, text=True, encoding="utf-8", check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    lines = [ln.strip() for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()] if log_file.is_file() else []
    counts: dict[str, int] = {}
    for ln in lines:
        counts[ln] = counts.get(ln, 0) + 1
    doc = json.loads(res0.stdout)
    out: dict[str, Any] = {
        "cold_ms": round(cold_ms, 2),
        "warm_median_ms": round(statistics.median(warm_ms), 2),
        "warm_min_ms": round(min(warm_ms), 2),
        "warm_max_ms": round(max(warm_ms), 2),
        "external_child_processes": len(lines),
        "external_child_breakdown": counts,
    }
    if isinstance(doc.get("source"), dict) and "canonical" in doc["source"]:
        out["resolved_canonical"] = doc["source"]["canonical"]
    elif "status" in doc:
        out["status"] = doc["status"]
    return out


def _measure_invoke_payload_runtime(bash: str, fx: dict[str, Any], *, warm_runs: int, work_dir: Path) -> dict[str, Any]:
    """Measure the shipped ``invoke-payload-runtime.sh`` launcher cold/warm startup and child counts on POSIX."""
    payload = Path(fx["payload"])
    src_plugin = REPO / "plugins" / "agent-worktrees"
    for sub in ("bin", "scripts"):
        dst_sub = payload / sub
        if not dst_sub.exists():
            shutil.copytree(src_plugin / sub, dst_sub)
    inv_env = dict(fx["env"])
    inv_env["AGENT_WORKTREES_PAYLOAD_ROOT"] = _to_sh(bash, payload)
    inv_env["AGENT_WORKTREES_NO_SELFPROVISION"] = "1"
    inv_env["COPILOT_HOME"] = _to_sh(bash, Path(fx["copilot"]))
    inv_env["COPILOT_EXTENSIONS_DURABLE_HOME"] = _to_sh(bash, Path(fx["durable"]))
    cwd = str(fx["project"]) if fx["project"] is not None else str(Path(fx["env"]["HOME"]))
    script_sh = _to_sh(bash, payload / "scripts" / "invoke-payload-runtime.sh")
    cmd = [bash, script_sh, "invocation-contract"]
    t0 = time.perf_counter()
    res0 = subprocess.run(
        cmd, env=inv_env, cwd=cwd, capture_output=True, text=True, encoding="utf-8", check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    cold_ms = (time.perf_counter() - t0) * 1000.0
    warm_ms: list[float] = []
    for _ in range(warm_runs):
        t = time.perf_counter()
        subprocess.run(
            cmd, env=inv_env, cwd=cwd, capture_output=True, text=True, encoding="utf-8", check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        warm_ms.append((time.perf_counter() - t) * 1000.0)
    shim_dir = work_dir / "shim"
    log_file = work_dir / "children.log"
    shim_sh = _make_counting_path_shim(bash, shim_dir, log_file)
    count_cmd = [
        bash, "--noprofile", "--norc", "-c",
        'export PATH="$1:$PATH"; shift; exec bash "$@"',
        "_", shim_sh, script_sh, "invocation-contract",
    ]
    subprocess.run(
        count_cmd, env=inv_env, cwd=cwd, capture_output=True, text=True, encoding="utf-8", check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    lines = [ln.strip() for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()] if log_file.is_file() else []
    counts: dict[str, int] = {}
    for ln in lines:
        counts[ln] = counts.get(ln, 0) + 1
    return {
        "exit_code": res0.returncode,
        "cold_ms": round(cold_ms, 2),
        "warm_median_ms": round(statistics.median(warm_ms), 2),
        "warm_min_ms": round(min(warm_ms), 2),
        "warm_max_ms": round(max(warm_ms), 2),
        "external_child_processes": len(lines),
        "external_child_breakdown": counts,
    }


def main() -> int:
    warm_runs = 3
    bash = _find_bash()
    unavailable: list[str] = []
    if os.name == "nt":
        unavailable.append("OS page-cache drop (requires elevated/kernel flush; cold numbers measure fresh temp fixture + first process start)")
        unavailable.append("strace/execve kernel fork count for Bash subshells (unavailable on Windows; external command counts measured via PATH shim)")
        unavailable.append("invoke-payload-runtime.sh and installation-context.sh status (POSIX-only account database lookup via getent//etc/passwd; measured installation_context.py status and installation-context.sh resolve on Windows)")
    elif shutil.which("strace") is None:
        unavailable.append("strace kernel fork count (strace not installed; external command counts measured via PATH shim)")
    if bash is None:
        unavailable.append("Bash launcher measurements (bash not available)")

    scenarios = [
        ("unstamped_outside_checkout", False, False),
        ("stamped_outside_checkout", True, False),
        ("unstamped_inside_checkout", False, True),
        ("stamped_inside_checkout", True, True),
    ]
    report: dict[str, Any] = {
        "platform": platform.platform(),
        "python": platform.python_version(),
        "bash": bash,
        "warm_runs": warm_runs,
        "unavailable_measurements": unavailable,
        "scenarios": {},
    }
    with tempfile.TemporaryDirectory(prefix="ic-bench-") as tmp:
        base = Path(tmp)
        for name, stamped, with_checkout in scenarios:
            fx = _seed_fixture(base / name, stamped=stamped, with_checkout=with_checkout)
            entry: dict[str, Any] = {
                "python_resolve": _measure_python(fx, warm_runs=warm_runs, subcommand="resolve"),
                "python_status": _measure_python(fx, warm_runs=warm_runs, subcommand="status"),
            }
            if bash is not None:
                entry["bash_resolve"] = _measure_bash(bash, fx, warm_runs=warm_runs, work_dir=base / f"{name}-count", subcommand="resolve")
                if os.name != "nt":
                    entry["bash_status"] = _measure_bash(bash, fx, warm_runs=warm_runs, work_dir=base / f"{name}-st-count", subcommand="status")
                    entry["invoke_payload_runtime_sh"] = _measure_invoke_payload_runtime(
                        bash, fx, warm_runs=warm_runs, work_dir=base / f"{name}-inv-count",
                    )
            report["scenarios"][name] = entry
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
