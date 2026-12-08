"""Opt-in observations of actual Manager code in a private retained generation."""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import os
import runpy
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType

import pytest
from agent_procutil import no_window_kwargs
from agent_procutil.daemon_instances import TEST_CONTEXT_ENV

from agent_machines.fleet_update import CommandResult, run_tier
from agent_machines.manager_capability import negotiate_manager_capability

pytestmark = [
    pytest.mark.portfolio_tier("T2"),
    pytest.mark.effect("process"),
    pytest.mark.effect("filesystem"),
    pytest.mark.skipif(
        not os.environ.get("MANAGER_PREPARED_READONLY_RUNTIME"),
        reason="requires explicit MANAGER_PREPARED_READONLY_RUNTIME; no automatic installation",
    ),
]
REPOSITORY = Path(__file__).resolve().parents[3]


def _runtime_owner() -> ModuleType:
    path = REPOSITORY / "worktree-manager/scripts/versioned_runtime.py"
    spec = importlib.util.spec_from_file_location("_manager_observation_fixture_runtime", path)
    assert spec is not None and spec.loader is not None
    owner = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = owner
    spec.loader.exec_module(owner)
    return owner


def _matching_package(environment: Path) -> tuple[Path, str]:
    packages = list(environment.glob("lib/python*/site-packages/worktree_manager"))
    assert len(packages) == 1, "prepared runtime must contain one installed Manager package"
    package = packages[0]
    source = REPOSITORY / "worktree-manager/src/worktree_manager"
    paths = sorted(source.rglob("*.py"))
    assert paths, "Manager source package is absent"
    for path in paths:
        assert path.read_bytes() == (package / path.relative_to(source)).read_bytes(), path
    tree = ast.parse((package / "__init__.py").read_text(encoding="utf-8"))
    versions = [
        node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "__version__"
                for target in node.targets)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    ]
    assert len(versions) == 1
    return package, versions[0]


@pytest.mark.parametrize("entrypoint", ["observer", "fleet"])
def test_actual_manager_observation_uses_nested_retained_runtime_without_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entrypoint: str,
) -> None:
    if sys.platform != "linux":
        pytest.skip("prepared Linux Manager runtime required")
    import resource

    prepared = Path(os.environ["MANAGER_PREPARED_READONLY_RUNTIME"])
    assert prepared.is_absolute() and (prepared / "pyvenv.cfg").is_file()
    _, version = _matching_package(prepared)
    home = tmp_path / "home with spaces"
    root = home / ".worktree-manager"
    slot = root / "versions" / version
    slot.mkdir(parents=True)
    shutil.copytree(prepared, slot / ".venv", symlinks=True)
    _matching_package(slot / ".venv")
    owner = _runtime_owner()
    owner.require_immutable_environment(slot)
    owner.retain_runtime_helpers(slot, complete=False)
    payload_hash = hashlib.sha256(b"private read-only observation fixture").hexdigest()
    (slot / "pyproject.toml").write_text(
        f'[project]\nversion="{version}"\n', encoding="utf-8",
    )
    (slot / "application.json").write_text(json.dumps({
        "name": "worktree-manager",
        "module": "worktree_manager.__main__:console_entry",
        "commands": ["worktree-manager"],
        "root_environment": "WORKTREE_MANAGER_ROOT",
        "default_directory": ".worktree-manager",
        "construction": {"runtime_version": version, "payload_hash": payload_hash},
    }), encoding="utf-8")
    owner.mark_complete(root, version, payload_hash=payload_hash)
    marker = root / "current-version"
    marker.write_text(version + "\n", encoding="utf-8")
    renderer = runpy.run_path(
        str(REPOSITORY / "libs/installer-engine/runtime_application_binstubs.py"),
    )
    command = home / ".local/bin/worktree-manager"
    command.parent.mkdir(parents=True)
    command.write_text(renderer["global_binstubs"](
        "worktree-manager", "WORKTREE_MANAGER_ROOT", ".worktree-manager", root=root,
    )["worktree-manager"], encoding="utf-8")
    command.chmod(0o700)
    unchanged = {
        path: path.read_bytes()
        for path in (marker, command, slot / ".install-complete.json", slot / "application.json")
    }
    environment = {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith((
            "PYTHON", "WORKTREE_MANAGER", "AGENT_", "COPILOT_", "GH_", "GITHUB_", "UV_", "XDG_",
        ))
    }
    if TEST_CONTEXT_ENV in os.environ:
        environment[TEST_CONTEXT_ENV] = os.environ[TEST_CONTEXT_ENV]
    environment.update({
        "HOME": str(home), "USERPROFILE": str(home),
        "APPDATA": str(home / "appdata"), "LOCALAPPDATA": str(home / "localappdata"),
        "XDG_CONFIG_HOME": str(home / "config"), "XDG_CACHE_HOME": str(home / "cache"),
        "XDG_DATA_HOME": str(home / "data"), "XDG_STATE_HOME": str(home / "state"),
        "WORKTREE_MANAGER_ROOT": str(root), "COPILOT_EXTENSIONS_TEST_CONTAINED": "1",
    })
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(root))
    allowed = [
        ["--version"], ["--help"], ["automatic-updates", "ownership", "--json"],
    ]
    calls: list[list[str]] = []
    updates: list[list[str]] = []
    expected = [
        str(slot / ".venv/bin/python"), "-I", "-S", "-B", "-X", "utf8",
        str(slot / ".runtime-bootstrap/runtime_launcher.py"), "-m", "worktree_manager",
    ]
    update_args = ["update", "--auto", "--automatic-trigger", "legacy-agent-machines"]

    def run(argv: list[str], *, timeout: float) -> CommandResult:
        assert argv[:len(expected)] == expected
        args = argv[len(expected):]
        if args == update_args:
            assert entrypoint == "fleet" and calls == allowed and not updates
            assert 0 < timeout < 3600
            updates.append(argv)
            return CommandResult(argv, 0, "inert update boundary; no update executed")
        assert len(calls) < len(allowed) and args == allowed[len(calls)]
        assert 0 < timeout <= 60
        calls.append(args)
        before = resource.getrusage(resource.RUSAGE_CHILDREN)
        started = time.perf_counter()
        result = subprocess.run(  # noqa: S603 - fixed retained fixture and read-only allowlist
            argv, cwd=home, env=environment, capture_output=True, text=True,
            timeout=timeout, **no_window_kwargs(),
        )
        after = resource.getrusage(resource.RUSAGE_CHILDREN)
        print(json.dumps({
            "fixture": "actual-manager-readonly", "stage": args,
            "wall_seconds": time.perf_counter() - started,
            "child_user_cpu_seconds": after.ru_utime - before.ru_utime,
            "child_system_cpu_seconds": after.ru_stime - before.ru_stime,
            "returncode": result.returncode, "stderr_characters": len(result.stderr),
            "cache": "uncontrolled", "publication": "synthetic private fixture",
        }))
        return CommandResult(argv, result.returncode, result.stdout, result.stderr)

    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    parent_before = resource.getrusage(resource.RUSAGE_SELF)
    started = time.perf_counter()
    if entrypoint == "observer":
        observed = negotiate_manager_capability(runner=run, home=home)
        assert observed.mode == "guarded"
        assert observed.selection.version == version
        assert list(observed.selection.invocation) == expected
        assert updates == []
    else:
        result = run_tier("sweep", opted_in=True, runner=run, home=home)
        assert result.status == "ok", result.detail
        assert result.steps[0].command == [*expected, *update_args]
        assert updates == [result.steps[0].command]
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    parent_after = resource.getrusage(resource.RUSAGE_SELF)
    print(json.dumps({
        "fixture": "actual-manager-readonly", "entrypoint": entrypoint,
        "wall_seconds": time.perf_counter() - started,
        "child_user_cpu_seconds": after.ru_utime - before.ru_utime,
        "child_system_cpu_seconds": after.ru_stime - before.ru_stime,
        "parent_user_cpu_seconds": parent_after.ru_utime - parent_before.ru_utime,
        "parent_system_cpu_seconds": parent_after.ru_stime - parent_before.ru_stime,
        "actual_probe_count": len(calls), "actual_update_count": 0,
        "cache": "uncontrolled", "publication": "synthetic private fixture",
    }))
    assert calls == allowed
    assert all(path.read_bytes() == content for path, content in unchanged.items())
    assert not (root / "automatic-updates.json").exists()
