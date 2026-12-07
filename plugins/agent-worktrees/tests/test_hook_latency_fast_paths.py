"""Focused regressions for hook latency fast paths and stateless native preToolUse."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = PLUGIN_ROOT / "scripts"


def test_hooks_json_session_end_avoids_powershell_management_cmdlets() -> None:
    data = json.loads((PLUGIN_ROOT / "hooks.json").read_text(encoding="utf-8"))
    cmd: str = data["hooks"]["sessionEnd"][0]["powershell"]
    for slow_cmdlet in ("Set-Location", "Get-Location", "Join-Path", "Test-Path"):
        assert slow_cmdlet not in cmd
    assert "[IO.Path]::Combine" in cmd
    assert "[IO.File]::Exists" in cmd


def test_hook_client_defers_fallback_only_stdlib_imports() -> None:
    code = (
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('hc', {str(SCRIPTS / 'hook_client.py')!r})\n"
        "assert spec and spec.loader\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "loaded = [n for n in ('subprocess', 'signal') if n in sys.modules]\n"
        "print(','.join(loaded))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", code],
        capture_output=True, text=True, timeout=15, check=True,
    )
    assert proc.stdout.strip() == ""


def test_stateless_native_pre_admission_skips_state_lock_but_keeps_deadline_and_priority() -> None:
    from agent_worktrees.hook_ipc import HookUnavailable
    from agent_worktrees.resident_hook_admission import (
        check_stateless_admission,
        is_stateless_native_pre,
    )

    assert is_stateless_native_pre("preToolUse", {"_agentWorktrees": {"nativePolicy": 1}}) is True
    assert is_stateless_native_pre("preToolUse", {"_agentWorktrees": {"nativePolicy": True}}) is False
    assert is_stateless_native_pre("preToolUse", {}) is False
    assert is_stateless_native_pre("postToolUse", {"_agentWorktrees": {"nativePolicy": 1}}) is False

    priority = threading.Event()
    check_stateless_admission(
        "preToolUse", time.time() + 5.0, priority,
        should_yield=lambda _k, ev: bool(ev.is_set()),
    )
    with pytest.raises(HookUnavailable) as expired:
        check_stateless_admission(
            "preToolUse", time.time() - 1.0, priority,
            should_yield=lambda _k, ev: bool(ev.is_set()),
        )
    assert expired.value.reason == "deadline-expired"

    priority.set()
    with pytest.raises(HookUnavailable) as yielded:
        check_stateless_admission(
            "preToolUse", time.time() + 5.0, priority,
            should_yield=lambda _k, ev: bool(ev.is_set()),
        )
    assert yielded.value.reason == "lifecycle-priority"


@pytest.mark.skipif(os.name != "nt", reason="PowerShell Windows hook fast-path test")
def test_managed_session_ancestor_cache_clears_between_calls_and_respects_skip_cache(
    tmp_path: Path,
) -> None:
    import shutil

    shell = shutil.which("pwsh") or shutil.which("powershell.exe")
    if not shell:
        pytest.skip("PowerShell executable unavailable")
    script = str(SCRIPTS / "managed-session.ps1").replace("'", "''")
    target = tmp_path / "a" / "b" / "c" / "file.txt"
    target.parent.mkdir(parents=True)
    target.write_text("ok", encoding="utf-8")
    ps = (
        f". '{script}'\n"
        "$script:verifiedUnlinkedAncestors = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)\n"
        f"$p1 = Get-PreparedWorktreesPath '{str(target).replace(chr(39), chr(39)*2)}'\n"
        "$cnt1 = $script:verifiedUnlinkedAncestors.Count\n"
        f"$p2 = Get-PreparedWorktreesPath '{str(target).replace(chr(39), chr(39)*2)}' -SkipCache\n"
        "if ($p1 -cne $p2 -or $cnt1 -lt 3) { Write-Error \"p1=$p1 p2=$p2 cnt1=$cnt1\"; exit 2 }\n"
        # Calling Test-PreparedManagedWorktreesSession on invalid input must restore prior cache state.
        "$script:verifiedUnlinkedAncestors = $null\n"
        "$ok = Test-PreparedManagedWorktreesSession -Raw '{}'\n"
        "if ($ok -or $null -ne $script:verifiedUnlinkedAncestors) { exit 3 }\n"
        "Write-Output 'PASS'\n"
    )
    proc = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-Command", ps],
        capture_output=True, text=True, timeout=20, check=False,
    )
    assert proc.returncode == 0 and "PASS" in proc.stdout, proc.stderr
