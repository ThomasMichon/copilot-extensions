"""Unit tests for tools/check-footprint-paths.py."""

from __future__ import annotations

import importlib.util
from pathlib import Path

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
        'bad_wm = Path.home() / ".worktree-manager"\n'
        'ok_allow = Path.home() / ".agent-bridge"  # footprint-path: allow remote-guest\n'
        '# Path.home() / ".agent-worktrees" comment is ignored\n',
        encoding="utf-8",
    )
    findings = guard.scan_repo(tmp_path)
    assert [(f.path, f.line) for f in findings] == [
        ("plugins/agent-example/src/example.py", 2),
        ("plugins/agent-example/src/example.py", 3),
    ]


def test_guard_flags_powershell_and_shell_legacy_paths(tmp_path: Path) -> None:
    ps1 = tmp_path / "plugins" / "agent-example" / "scripts" / "hook.ps1"
    ps1.parent.mkdir(parents=True)
    ps1.write_text(
        '$r = Join-Path $env:USERPROFILE ".agent-worktrees"\n'
        '$ok = Join-Path $env:USERPROFILE ".agent-worktrees" # footprint-path: allow legacy-probe\n',
        encoding="utf-8",
    )
    sh = tmp_path / "plugins" / "agent-example" / "scripts" / "hook.sh"
    sh.write_text('ROOT="$HOME/.agent-bridge"\n', encoding="utf-8")
    findings = guard.scan_repo(tmp_path)
    assert {(f.path, f.line) for f in findings} == {
        ("plugins/agent-example/scripts/hook.ps1", 1),
        ("plugins/agent-example/scripts/hook.sh", 1),
    }


def test_guard_allows_central_footprint_library(tmp_path: Path) -> None:
    central = tmp_path / "libs" / "agent-procutil" / "src" / "agent_procutil" / "footprint.py"
    central.parent.mkdir(parents=True)
    central.write_text('p = Path.home() / ".agent-worktrees"\n', encoding="utf-8")
    assert guard.scan_repo(tmp_path) == []
