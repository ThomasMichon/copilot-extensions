"""Fixture tests for launch-session.{ps1,sh} runtime resolution across footprints.

Exercises the real ``worktree-manager/bin/launch-session.ps1`` (and ``.sh``) under:
- cold ``install-footprint=new`` with ``apps\\agent-worktrees\\bin\\resolve-runtime.ps1`` present (no migration record);
- cold ``install-footprint=new`` with ``bin\\resolve-runtime.ps1`` absent (direct complete-slot fallback);
- legacy ``~/.agent-worktrees`` footprint;
- cold ``install-footprint=new`` ``--no-mux`` end-to-end resume execution and mux-mode resolve; and
- fail-closed refusal when the selected slot lacks a valid ``.install-complete.json`` or resolver returns null.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import venv
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[2]
LAUNCHER_PS1 = REPO / "worktree-manager" / "bin" / "launch-session.ps1"
LAUNCHER_SH = REPO / "worktree-manager" / "bin" / "launch-session.sh"
CANONICAL_RESOLVER_PS1 = REPO / "plugins" / "agent-worktrees" / "scripts" / "resolve-runtime.ps1"
CANONICAL_RESOLVER_SH = REPO / "plugins" / "agent-worktrees" / "scripts" / "resolve-runtime.sh"
PWSH = shutil.which("pwsh") or shutil.which("powershell")
BASH = (
    shutil.which("bash", path=r"C:\Program Files\Git\bin")
    or shutil.which("bash", path=r"C:\Program Files\Git\usr\bin")
    or shutil.which("bash")
)

_STUB_MAIN = """\
from __future__ import annotations
import json
import os
import sys
from pathlib import Path

log_file = Path(os.environ["AW_TEST_LOG"])
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({"exe": sys.executable, "argv": sys.argv[1:]}) + "\\n")

args = sys.argv[1:]
if "resolve" in args:
    worktree_dir = Path(os.environ["AW_TEST_WORKTREE"])
    marker = os.environ["AW_TEST_EXEC_MARKER"]
    no_mux = os.environ.get("AW_TEST_NO_MUX", "1") == "1"
    plan = {
        "action": "exec",
        "worktree_id": "wt-resume-1",
        "project": "demo",
        "work_dir": str(worktree_dir),
        "cwd": str(worktree_dir),
        "no_mux": no_mux,
        "cmd": [
            sys.executable,
            "-c",
            (
                "from pathlib import Path; import os, sys; "
                "Path(os.environ['AW_TEST_EXEC_MARKER']).write_text("
                "'resumed:' + sys.executable, encoding='utf-8')"
            ),
        ],
        "env": {},
    }
    print(json.dumps(plan))
    raise SystemExit(0)
if "agent-policy" in args:
    print(json.dumps({"allowed": True, "decision": "allow"}))
    raise SystemExit(0)
raise SystemExit(0)
"""


def _site_packages(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Lib" / "site-packages"
    candidates = list((venv_dir / "lib").glob("python*/site-packages"))
    if candidates:
        return candidates[0]
    ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    return venv_dir / "lib" / ver / "site-packages"


def _create_slot(
    root: Path,
    version: str,
    *,
    complete: bool = True,
    with_resolver_ps1: bool = False,
    with_resolver_sh: bool = False,
    fenced_resolver: bool = False,
) -> Path:
    slot = root / "versions" / version
    venv_dir = slot / ".venv"
    venv.EnvBuilder(with_pip=False, symlinks=False).create(venv_dir)
    pkg = _site_packages(venv_dir) / "agent_worktrees"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__main__.py").write_text(_STUB_MAIN, encoding="utf-8")
    (_site_packages(venv_dir) / "repository_policy.py").write_text(
        "def validate_hosting_result(_value: object) -> None:\n    return None\n",
        encoding="utf-8",
    )
    (root / "current-version").write_text(version + "\n", encoding="utf-8")
    if complete:
        (slot / ".install-complete.json").write_text(
            json.dumps({
                "version": version,
                "completed_at": "2026-12-22T00:00:00Z",
                "pid": 1234,
            }),
            encoding="utf-8",
        )
    if with_resolver_ps1 or fenced_resolver:
        (root / "bin").mkdir(parents=True, exist_ok=True)
        if fenced_resolver:
            (root / "bin" / "resolve-runtime.ps1").write_text(
                "$AwPy = $null\n$AwFenced = 'mig-1'\n", encoding="utf-8",
            )
        else:
            shutil.copyfile(CANONICAL_RESOLVER_PS1, root / "bin" / "resolve-runtime.ps1")
    if with_resolver_sh:
        (root / "bin").mkdir(parents=True, exist_ok=True)
        shutil.copyfile(CANONICAL_RESOLVER_SH, root / "bin" / "resolve-runtime.sh")
    return venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def _clean_env(home: Path, worktree: Path, log_path: Path, exec_marker: Path, *, no_mux: bool) -> dict[str, str]:
    env = {
        k: v for k, v in os.environ.items()
        if k.upper() not in {
            "AGENT_RT_ROOT",
            "AGENT_HOME",
            "AGENT_WORKTREES_ROOT",
            "AGENT_WORKTREES_LAUNCH_RUNTIME_ROOT",
            "COPILOT_EXTENSIONS_CONTEXT",
            "WORKTREE_NO_MUX",
            "PYTHONPATH",
            "PYTHONHOME",
            "VIRTUAL_ENV",
        }
    }
    env.update({
        "USERPROFILE": str(home),
        "HOME": str(home),
        "AGENT_HOME": str(home),
        "PATH": os.pathsep.join([str(Path(sys.executable).parent), str(Path(str(PWSH)).parent)]) if PWSH else os.environ.get("PATH", ""),
        "AW_TEST_LOG": str(log_path),
        "AW_TEST_WORKTREE": str(worktree),
        "AW_TEST_EXEC_MARKER": str(exec_marker),
        "AW_TEST_NO_MUX": "1" if no_mux else "0",
        "AGENT_WORKTREES_NO_SELF_UPDATE": "1",
    })
    return env


@pytest.mark.skipif(os.name != "nt" or not PWSH, reason="Windows PowerShell launcher test")
@pytest.mark.parametrize(
    ("footprint", "with_resolver"),
    [
        ("new", True),
        ("new", False),
        ("legacy", True),
    ],
)
def test_launch_session_ps1_resolves_and_resumes_no_mux_across_footprints(
    tmp_path: Path, footprint: str, with_resolver: bool,
) -> None:
    """launch-session.ps1 must resolve and execute a --no-mux resume on:
    1. cold install-footprint=new with apps\\agent-worktrees\\bin\\resolve-runtime.ps1 present;
    2. cold install-footprint=new with bin\\resolve-runtime.ps1 absent (direct complete-slot fallback);
    3. legacy ~/.agent-worktrees footprint."""
    home = tmp_path / "home"
    worktree = tmp_path / "wt"
    worktree.mkdir(parents=True)
    log_path = tmp_path / "calls.jsonl"
    exec_marker = tmp_path / "exec.txt"

    if footprint == "new":
        suite = home / ".copilot-extensions"
        suite.mkdir(parents=True)
        (suite / "install-footprint").write_text("new\n", encoding="utf-8")
        runtime_root = suite / "apps" / "agent-worktrees"
        version = "1.51.24-dev1+source.a1b2c3d4.profile.0123456789abcdef"
    else:
        runtime_root = home / ".agent-worktrees"
        version = "1.51.24-dev1"

    expected_py = _create_slot(runtime_root, version, complete=True, with_resolver_ps1=with_resolver)
    env = _clean_env(home, worktree, log_path, exec_marker, no_mux=True)
    result = subprocess.run(
        [
            str(PWSH), "-NoProfile", "-NoLogo", "-ExecutionPolicy", "Bypass",
            "-File", str(LAUNCHER_PS1), "--worktree-id", "wt-resume-1", "--no-mux",
        ],
        cwd=worktree,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
    assert exec_marker.is_file(), f"resume command did not execute: stderr={result.stderr}"
    assert exec_marker.read_text(encoding="utf-8").startswith("resumed:")
    calls: list[dict[str, Any]] = [
        json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert any("resolve" in call["argv"] for call in calls)
    for call in calls:
        assert Path(call["exe"]).resolve() == expected_py.resolve()


@pytest.mark.skipif(os.name != "nt" or not PWSH, reason="Windows PowerShell launcher test")
def test_launch_session_ps1_cold_new_footprint_mux_resume_resolves_without_venv_error(
    tmp_path: Path,
) -> None:
    """In normal mux resume mode (without --no-mux) on a cold install-footprint=new
    host lacking bin\\resolve-runtime.ps1, launch-session.ps1 must resolve the
    selected slot and invoke agent_worktrees resolve instead of aborting with
    'Venv not found'."""
    home = tmp_path / "home"
    worktree = tmp_path / "wt"
    worktree.mkdir(parents=True)
    log_path = tmp_path / "calls.jsonl"
    exec_marker = tmp_path / "exec.txt"
    suite = home / ".copilot-extensions"
    suite.mkdir(parents=True)
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    runtime_root = suite / "apps" / "agent-worktrees"
    expected_py = _create_slot(runtime_root, "1.51.24-dev1", complete=True, with_resolver_ps1=False)

    env = _clean_env(home, worktree, log_path, exec_marker, no_mux=False)
    # Remove psmux from PATH so mux mode stops cleanly right after resolve rather than spawning a live pane.
    env["PATH"] = str(Path(sys.executable).parent)
    result = subprocess.run(
        [
            str(PWSH), "-NoProfile", "-NoLogo", "-ExecutionPolicy", "Bypass",
            "-File", str(LAUNCHER_PS1), "--worktree-id", "wt-resume-1",
        ],
        cwd=worktree,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert "Venv not found" not in result.stderr
    calls: list[dict[str, Any]] = [
        json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert any("resolve" in call["argv"] for call in calls)
    assert Path(calls[0]["exe"]).resolve() == expected_py.resolve()


@pytest.mark.skipif(os.name != "nt" or not PWSH, reason="Windows PowerShell launcher test")
@pytest.mark.parametrize("mode", ["incomplete-slot", "fenced-resolver"])
def test_launch_session_ps1_fails_closed_on_incomplete_slot_or_fenced_resolver(
    tmp_path: Path, mode: str,
) -> None:
    """Direct slot fallback must refuse a slot without a matching .install-complete.json,
    and must never bypass a present resolve-runtime.ps1 that returned null (e.g. fenced)."""
    home = tmp_path / "home"
    worktree = tmp_path / "wt"
    worktree.mkdir(parents=True)
    log_path = tmp_path / "calls.jsonl"
    exec_marker = tmp_path / "exec.txt"
    suite = home / ".copilot-extensions"
    suite.mkdir(parents=True)
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    runtime_root = suite / "apps" / "agent-worktrees"
    _create_slot(
        runtime_root,
        "1.51.24-dev1",
        complete=(mode == "fenced-resolver"),
        fenced_resolver=(mode == "fenced-resolver"),
    )

    env = _clean_env(home, worktree, log_path, exec_marker, no_mux=True)
    result = subprocess.run(
        [
            str(PWSH), "-NoProfile", "-NoLogo", "-ExecutionPolicy", "Bypass",
            "-File", str(LAUNCHER_PS1), "--worktree-id", "wt-resume-1", "--no-mux",
        ],
        cwd=worktree,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode != 0
    assert "Venv not found" in (result.stdout + result.stderr)
    assert not exec_marker.exists()


@pytest.mark.skipif(os.name != "nt" or not PWSH, reason="Windows PowerShell launcher test")
@pytest.mark.parametrize("mode", ["active-fence", "recovery-corrupt-selector"])
def test_launch_session_ps1_fallback_honors_migration_fence_and_recovery(
    tmp_path: Path, mode: str,
) -> None:
    """When bin\\resolve-runtime.ps1 is absent, direct-slot fallback must still honor
    footprint-migration/fence and footprint-migration/recovery instead of executing Worktrees."""
    home = tmp_path / "home"
    worktree = tmp_path / "wt"
    worktree.mkdir(parents=True)
    log_path = tmp_path / "calls.jsonl"
    exec_marker = tmp_path / "exec.txt"
    suite = home / ".copilot-extensions"
    mig_dir = suite / "footprint-migration"
    mig_dir.mkdir(parents=True)
    if mode == "active-fence":
        (suite / "install-footprint").write_text("new\n", encoding="utf-8")
        runtime_root = suite / "apps" / "agent-worktrees"
        _create_slot(runtime_root, "1.51.24-dev1", complete=True, with_resolver_ps1=False)
        (mig_dir / "fence").write_text(f"{os.getpid()} {int(time.time()) + 600} mig-copy\n", encoding="ascii")
        expected_msg = "footprint migration mig-copy is copying state"
    else:
        (suite / "install-footprint").write_text("corrupt-selector\n", encoding="utf-8")
        runtime_root = home / ".agent-worktrees"
        _create_slot(runtime_root, "1.51.24-dev1", complete=True, with_resolver_ps1=False)
        (mig_dir / "recovery").write_text("mig-rollback\n", encoding="ascii")
        expected_msg = "footprint migration mig-rollback left the install-footprint selector unreadable"

    env = _clean_env(home, worktree, log_path, exec_marker, no_mux=True)
    env["AGENT_RT_FENCE_WAIT"] = "0"
    result = subprocess.run(
        [
            str(PWSH), "-NoProfile", "-NoLogo", "-ExecutionPolicy", "Bypass",
            "-File", str(LAUNCHER_PS1), "--worktree-id", "wt-resume-1", "--no-mux",
        ],
        cwd=worktree,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode != 0
    assert expected_msg in result.stderr
    assert not exec_marker.exists()
    assert not log_path.exists()


def _posix_path(path: Path) -> str:
    value = path.as_posix()
    return "/" + value[0].lower() + value[2:] if os.name == "nt" else value


def _extract_sh_fallback_functions() -> str:
    text = LAUNCHER_SH.read_text(encoding="utf-8")
    start = text.index("_fallback_follow_selector() {")
    end = text.index("resolve_runtime_python() {")
    # Extract only the function definitions (skipping the top-level RUNTIME_DIR block).
    block = text[start:end]
    first_fn_end = block.index("\ncase \"${AGENT_HOME:-}\"")
    second_fn_start = block.index("_fallback_fence_active() {")
    return block[:first_fn_end] + "\n" + block[second_fn_start:]


@pytest.mark.skipif(not BASH, reason="bash unavailable")
def test_launch_session_sh_fallback_rejects_truncated_marker_and_honors_migration_guards(
    tmp_path: Path,
) -> None:
    """POSIX direct-slot fallback must validate the complete .install-complete.json schema
    (rejecting truncated markers) and honor footprint-migration fence and recovery guards."""
    text = LAUNCHER_SH.read_text(encoding="utf-8")
    assert "$suite/install-footprint" in text
    assert '_fallback_follow_selector "$_AGENT_HOME/.copilot-extensions"' in text
    assert ".copilot-extensions/apps/agent-worktrees" in text
    assert "_resolve_direct_slot_python" in text
    assert 'AGENT_RT_ROOT="$RUNTIME_DIR"' in text
    syntax = subprocess.run(
        [str(BASH), "-n", str(LAUNCHER_SH)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr

    funcs = _extract_sh_fallback_functions()
    home = tmp_path / "home"
    suite = home / ".copilot-extensions"
    app_root = suite / "apps" / "agent-worktrees"
    version = "1.51.24-dev1"
    slot = app_root / "versions" / version
    py_bin = slot / ".venv" / "bin" / "python"
    py_bin.parent.mkdir(parents=True, exist_ok=True)
    py_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    py_bin.chmod(0o755)
    (app_root / "current-version").write_text(version + "\n", encoding="utf-8")
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")

    home_posix = _posix_path(home)
    app_posix = _posix_path(app_root)
    marker = slot / ".install-complete.json"

    def _run_sh_fallback(extra_setup: str = "") -> subprocess.CompletedProcess[str]:
        script = (
            "set -euo pipefail\n"
            f'HOME="{home_posix}"\n'
            f'_AGENT_HOME="{home_posix}"\n'
            "export AGENT_RT_FENCE_WAIT=0\n"
            f"{funcs}\n"
            f"{extra_setup}\n"
            f'_resolve_direct_slot_python "{app_posix}"\n'
        )
        script_path = tmp_path / "run_sh_fallback.sh"
        script_path.write_text(script, encoding="utf-8", newline="\n")
        return subprocess.run(
            [str(BASH), _posix_path(script_path)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )

    # 1. Truncated marker containing '"version": "1.51.24-dev1"' must be rejected.
    marker.write_text(f'{{"version": "{version}", ', encoding="utf-8")
    truncated = _run_sh_fallback()
    assert truncated.returncode != 0, f"truncated marker unexpectedly accepted: {truncated.stdout}"

    # 2. Valid complete marker resolves the slot interpreter.
    marker.write_text(
        json.dumps({"version": version, "completed_at": "2026-12-22T00:00:00Z", "pid": 42}),
        encoding="utf-8",
    )
    valid = _run_sh_fallback()
    assert valid.returncode == 0, valid.stderr
    assert valid.stdout.strip().endswith("/bin/python")

    # 3. Active migration fence blocks direct-slot fallback (including with trailing/repeated slashes).
    mig_dir = suite / "footprint-migration"
    mig_dir.mkdir(parents=True, exist_ok=True)
    fenced = _run_sh_fallback(
        f'HOME="{home_posix}/"\n'
        f'printf "%s %s mig-sh\\n" "$$" "$(( $(date +%s) + 600 ))" > "{home_posix}/.copilot-extensions/footprint-migration/fence"'
    )
    assert fenced.returncode != 0
    assert "footprint migration mig-sh is copying state" in fenced.stderr
    (mig_dir / "fence").write_bytes(b"1 1\x00 fixture-owner\n")
    malformed = _run_sh_fallback()
    assert malformed.returncode != 0
    assert "write fence is unreadable or invalid" in malformed.stderr
    (mig_dir / "fence").unlink(missing_ok=True)

    (mig_dir / "reconciliation-hold").write_text("fixture\n", encoding="ascii")
    held = _run_sh_fallback()
    assert held.returncode != 0
    assert "reconciliation holds writers" in held.stderr
    (mig_dir / "reconciliation-hold").unlink()

    # 4. Unresolved rollback recovery marker + unreadable/corrupt or trailing-blank-line selector blocks fallback.
    (suite / "install-footprint").write_text("new\n\n", encoding="utf-8")
    (mig_dir / "recovery").write_text("mig-rec\n", encoding="ascii")
    recovery = _run_sh_fallback()
    assert recovery.returncode != 0
    assert "footprint migration mig-rec left the install-footprint selector unreadable" in recovery.stderr

    # 5. Path normalization preserves leading '//' (UNC) while collapsing internal/trailing slashes.
    norm_script = tmp_path / "norm_check.sh"
    norm_script.write_text(
        "set -euo pipefail\n"
        f"{funcs}\n"
        'printf "%s|%s|%s\\n" '
        '"$(_normalize_posix_path "//server/share//home/")" '
        '"$(_normalize_posix_path "///tmp//home/")" '
        '"$(_normalize_posix_path "/tmp//home///")"\n',
        encoding="utf-8",
        newline="\n",
    )
    norm_res = subprocess.run(
        [str(BASH), _posix_path(norm_script)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert norm_res.returncode == 0, norm_res.stderr
    assert norm_res.stdout.strip() == "//server/share/home|/tmp/home|/tmp/home"

