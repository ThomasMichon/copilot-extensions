"""Fixed-generation dispatch through the real canonical retention bootstrap."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from agent_procutil import no_window_kwargs

from agent_machines import manager_compatibility as compatibility
from agent_machines.fleet_update import CommandResult

from ._manager_capability_helpers import ownership_reply
from ._manager_compatibility_helpers import CURRENT_HELP, InstalledManager, installed_manager


def _install_probe_cli(installation: InstalledManager) -> None:
    site = installation.slot / (
        "Lib/site-packages" if os.name == "nt" else
        f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
    )
    (site / "sitecustomize.py").write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "runtime = sys.modules['_retained_versioned_runtime']\n"
        "slot = Path(sys.prefix)\n"
        "try:\n"
        "    with runtime._kernel_lease(slot.parent.parent, slot.name,\n"
        "                               kind='retention', shared=False, timeout=0):\n"
        "        held = False\n"
        "except TimeoutError:\n"
        "    held = True\n"
        "(slot.parent.parent / 'site-lease-evidence').write_text(str(held))\n",
        encoding="utf-8",
    )
    (site / "worktree_manager/__main__.py").write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "from . import __version__\n"
        "slot = Path(sys.prefix)\n"
        "root = slot.parent.parent\n"
        "runtime = sys.modules['_retained_versioned_runtime']\n"
        "try:\n"
        "    with runtime._kernel_lease(root, slot.name, kind='retention',\n"
        "                               shared=False, timeout=0):\n"
        "        held = False\n"
        "except TimeoutError:\n"
        "    held = True\n"
        "assert held, 'CLI imported without canonical retention'\n"
        "assert (root / 'site-lease-evidence').read_text() == 'True'\n"
        "args = sys.argv[1:]\n"
        "with (root / 'dispatch-evidence.jsonl').open('a') as stream:\n"
        "    stream.write(json.dumps({'args': args, 'prefix': str(slot),\n"
        "                             'file': __file__, 'retained': held}) + '\\n')\n"
        "if args == ['--version']:\n"
        "    print('worktree-manager ' + __version__)\n"
        "elif args == ['--help']:\n"
        f"    print({CURRENT_HELP!r}, end='')\n"
        "elif args == ['automatic-updates', 'ownership', '--json']:\n"
        f"    print(json.dumps({ownership_reply(installation.root)!r}))\n"
        "else:\n"
        "    assert args == ['update', '--auto', '--automatic-trigger', 'legacy-agent-machines']\n"
        "    print('qualified retained generation executed')\n",
        encoding="utf-8",
    )


def _run(argv: list[str], *, timeout: int) -> CommandResult:
    """Emit fixture-only direct-child wall samples in the explicit measurement flow."""
    started = time.perf_counter()
    result = subprocess.run(
        argv, capture_output=True, text=True, timeout=timeout, **no_window_kwargs(),
    )
    stage = next(
        (name for name in ("--version", "--help", "ownership", "update") if name in argv),
        "lease-release",
    )
    print(json.dumps({
        "fixture": "retained-manager", "stage": stage,
        "wall_seconds": time.perf_counter() - started, "returncode": result.returncode,
        "cpu": "unmeasured", "cache": "uncontrolled",
    }))
    return CommandResult(argv, result.returncode, result.stdout, result.stderr)


@pytest.mark.parametrize("change", ["marker", "stub", "both"])
def test_guarded_dispatch_pins_the_qualified_generation_across_final_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    installation = installed_manager(tmp_path, monkeypatch, retained=True)
    _install_probe_cli(installation)
    legacy = installation.root / "versions/0.1.0"
    legacy.mkdir()
    (legacy / ".install-complete").touch()
    (legacy / "legacy-sentinel").write_text("must not execute", encoding="utf-8")
    calls: list[list[str]] = []

    def rollback_at_dispatch(argv: list[str], *, timeout: int) -> CommandResult:
        args = installation.arguments(argv)
        calls.append(args)
        if args[0] == "update":
            if change in {"marker", "both"}:
                (installation.root / "current-version").write_text("0.1.0\n", encoding="utf-8")
            if change in {"stub", "both"}:
                installation.command.write_text("foreign rolled-back stub", encoding="utf-8")
        return _run(argv, timeout=timeout)

    result = compatibility.run_compatible_manager_update(
        runner=rollback_at_dispatch, home=installation.home,
    )
    assert result.status == "ok", result.detail
    assert result.mode == "guarded"
    assert result.command == [
        *installation.invocation, "update", "--auto", "--automatic-trigger", "legacy-agent-machines",
    ]
    assert calls == [
        ["--version"], ["--help"], ["automatic-updates", "ownership", "--json"],
        ["update", "--auto", "--automatic-trigger", "legacy-agent-machines"],
    ]
    evidence = [
        json.loads(line)
        for line in (installation.root / "dispatch-evidence.jsonl").read_text().splitlines()
    ]
    assert len(evidence) == 4 and all(item["retained"] for item in evidence)
    assert all(Path(item["prefix"]) == installation.slot for item in evidence)
    assert all(Path(item["file"]).is_relative_to(installation.slot) for item in evidence)
    release = _run([
        installation.invocation[0], "-I", "-S", "-B", "-c",
        "import importlib.util,sys; from pathlib import Path; "
        "p=Path(sys.argv[1]); "
        "s=importlib.util.spec_from_file_location('fixture_runtime',p/'versioned_runtime.py'); "
        "m=importlib.util.module_from_spec(s); sys.modules[s.name]=m; s.loader.exec_module(m); "
        "lease=m._kernel_lease(Path(sys.argv[2]),sys.argv[3],kind='retention',shared=False,timeout=0); "
        "lease.__enter__(); lease.__exit__(None,None,None); print('released')",
        str(installation.slot / ".runtime-bootstrap"), str(installation.root),
        installation.slot.name,
    ], timeout=10)
    assert release.returncode == 0, release.output
    assert release.stdout.strip() == "released"


@pytest.mark.parametrize("missing", [
    ".install-complete.json", ".runtime-bootstrap/runtime_launcher.py",
])
def test_generation_removed_after_qualification_refuses_without_legacy_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str,
) -> None:
    installation = installed_manager(tmp_path, monkeypatch, retained=True)
    _install_probe_cli(installation)
    calls: list[list[str]] = []

    def remove_at_dispatch(argv: list[str], *, timeout: int) -> CommandResult:
        args = installation.arguments(argv)
        calls.append(args)
        if args[0] == "update":
            (installation.slot / missing).unlink()
            (installation.root / "current-version").write_text("0.1.0", encoding="utf-8")
        return _run(argv, timeout=timeout)

    result = compatibility.run_compatible_manager_update(
        runner=remove_at_dispatch, home=installation.home,
    )
    assert result.status == "error" and result.mode == "guarded"
    assert len(calls) == 4
    assert calls[-1] == ["update", "--auto", "--automatic-trigger", "legacy-agent-machines"]
    assert len((installation.root / "dispatch-evidence.jsonl").read_text().splitlines()) == 3
