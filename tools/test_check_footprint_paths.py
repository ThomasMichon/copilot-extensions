"""Unit tests for tools/check-footprint-paths.py."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import subprocess
import sys

_SCRIPT = Path(__file__).resolve().with_name("check-footprint-paths.py")
_SPEC = importlib.util.spec_from_file_location("check_footprint_paths_mod", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
guard = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = guard
_SPEC.loader.exec_module(guard)


def test_guard_flags_hardcoded_legacy_paths_and_honors_inline_allow(tmp_path: Path) -> None:
    target = tmp_path / "plugins" / "agent-example" / "src" / "example.py"
    target.parent.mkdir(parents=True)
    target.write_text(
        'from pathlib import Path\n'
        'bad = Path.home() / ".agent-bridge"\n'
        'bad_sub = Path.home() / ".agent-bridge/providers.d"\n'
        'bad_tilde = Path("~/.agent-worktrees/sources").expanduser()\n'
        'bad_wm = Path.home() / ".worktree-manager"\n'
        'ok_allow = Path.home() / ".agent-bridge"  # footprint-path: allow remote-guest\n'
        '# Path.home() / ".agent-worktrees" comment is ignored\n',
        encoding="utf-8",
    )
    findings = guard.scan_repo(tmp_path)
    assert [(f.path, f.line) for f in findings] == [
        ("plugins/agent-example/src/example.py", 2),
        ("plugins/agent-example/src/example.py", 3),
        ("plugins/agent-example/src/example.py", 4),
        ("plugins/agent-example/src/example.py", 5),
    ]


def test_guard_flags_powershell_and_shell_legacy_paths(tmp_path: Path) -> None:
    ps1 = tmp_path / "plugins" / "agent-example" / "scripts" / "hook.ps1"
    ps1.parent.mkdir(parents=True)
    ps1.write_text(
        '$r = Join-Path $env:USERPROFILE ".agent-worktrees"\n'
        '$h = Join-Path $HOME ".worktree-manager"\n'
        '$c = [IO.Path]::Combine($env:USERPROFILE, ".agent-worktrees", "logs")\n'
        '$ok = Join-Path $env:USERPROFILE ".agent-worktrees" # footprint-path: allow legacy-probe\n',
        encoding="utf-8",
    )
    sh = tmp_path / "plugins" / "agent-example" / "scripts" / "hook.sh"
    sh.write_text(
        'ROOT="$HOME/.agent-bridge"\n'
        'BRACED="${HOME}/.agent-codespaces/state"\n',
        encoding="utf-8",
    )
    findings = guard.scan_repo(tmp_path)
    assert {(f.path, f.line) for f in findings} == {
        ("plugins/agent-example/scripts/hook.ps1", 1),
        ("plugins/agent-example/scripts/hook.ps1", 2),
        ("plugins/agent-example/scripts/hook.ps1", 3),
        ("plugins/agent-example/scripts/hook.sh", 1),
        ("plugins/agent-example/scripts/hook.sh", 2),
    }


def test_guard_changed_since_scans_only_added_lines(tmp_path: Path) -> None:
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)

    target = tmp_path / "plugins" / "agent-example" / "src" / "example.py"
    target.parent.mkdir(parents=True)
    target.write_text(
        'from pathlib import Path\n'
        'EXISTING = Path.home() / ".agent-bridge"\n'
        'OTHER = 1\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=tmp_path, check=True, capture_output=True)
    base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()

    # Unrelated edit to a grandfathered file must not fail changed-since mode.
    target.write_text(
        'from pathlib import Path\n'
        'EXISTING = Path.home() / ".agent-bridge"\n'
        'OTHER = 2\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "unrelated"], cwd=tmp_path, check=True, capture_output=True)
    assert guard.scan_repo(tmp_path, base=base_sha, head="HEAD") == []

    # Adding a new hardcoded legacy line must be caught.
    target.write_text(
        'from pathlib import Path\n'
        'EXISTING = Path.home() / ".agent-bridge"\n'
        'OTHER = 2\n'
        'ADDED = Path.home() / ".agent-logger"\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "add-legacy"], cwd=tmp_path, check=True, capture_output=True)
    findings = guard.scan_repo(tmp_path, base=base_sha, head="HEAD")
    assert [(f.path, f.line) for f in findings] == [("plugins/agent-example/src/example.py", 4)]
    added_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()

    # Scanning a non-checked-out --head still reports its added legacy path.
    unicode_target = tmp_path / "plugins" / "agent-example" / "src" / "caf\u00e9.py"
    unicode_target.write_text('X = Path.home() / ".agent-bridge"\n', encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "add-unicode"], cwd=tmp_path, check=True, capture_output=True)
    added_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()

    subprocess.run(["git", "checkout", base_sha], cwd=tmp_path, check=True, capture_output=True)
    findings_detached = guard.scan_repo(tmp_path, base=base_sha, head=added_sha)
    assert {(f.path, f.line) for f in findings_detached} == {
        ("plugins/agent-example/src/example.py", 4),
        ("plugins/agent-example/src/caf\u00e9.py", 1),
    }


def test_guard_allows_central_footprint_library(tmp_path: Path) -> None:
    central = tmp_path / "libs" / "agent-procutil" / "src" / "agent_procutil" / "footprint.py"
    central.parent.mkdir(parents=True)
    central.write_text('p = Path.home() / ".agent-worktrees"\n', encoding="utf-8")
    assert guard.scan_repo(tmp_path) == []
