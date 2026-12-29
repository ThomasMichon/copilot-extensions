"""Exercise installer identity helpers without invoking the installers."""

from __future__ import annotations

import os
import runpy
import subprocess
from pathlib import Path

import pytest

from tests.test_action_native_sh import BASH, SCRIPTS, _function
from tests.test_windows_scheduling_policy import SHELL

bash_only = pytest.mark.skipif(not BASH or os.name == "nt", reason="native POSIX bash")


def _projects(path: Path, *names: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    entries = "".join(f"  {name}:\n    adopted: true\n" for name in names)
    path.write_text("projects:\n" + entries, encoding="utf-8")


def _shell_helper(home: Path, name: str, **env: str) -> list[str]:
    helpers = (
        "_registry_path_key", "_worktrees_footprint", "_selected_worktrees_registry",
        "_adopted_projects", "_worktrees_machine",
    )
    script = "set -uo pipefail\n" + "\n".join(map(_function, helpers)) + f"\n{name} || true\n"
    result = subprocess.run(
        [BASH, "-c", script], capture_output=True, check=True, text=True, timeout=10,
        env={"PATH": os.environ["PATH"], "HOME": str(home), **env},
    )
    assert not result.stderr
    return result.stdout.splitlines()


def _read(home: Path, **env: str) -> list[str]:
    return _shell_helper(home, "_adopted_projects", **env)


@bash_only
def test_installer_uses_only_the_selected_default_registry(tmp_path: Path) -> None:
    suite = tmp_path / ".copilot-extensions"
    legacy = tmp_path / ".agent-worktrees" / "projects.yaml"
    projects = suite / "registry" / "projects.yaml"
    selector = suite / "install-footprint"
    _projects(legacy, "legacy-project")
    _projects(projects, "new-project")

    assert _read(tmp_path) == ["legacy-project"]
    default_app = str(suite / "apps" / "agent-dispatch")
    assert _read(tmp_path, INSTALL_DIR=default_app) == []
    selector.write_bytes(b"new\r\n")
    assert _read(tmp_path) == ["new-project"]
    assert _read(tmp_path, INSTALL_DIR=str(suite / "apps" / "agent-dispatch")) == ["new-project"]
    projects.unlink()
    assert _read(tmp_path) == []
    projects.symlink_to(legacy)
    assert _read(tmp_path) == []
    projects.unlink()
    projects.parent.rmdir()
    projects.parent.symlink_to(legacy.parent, target_is_directory=True)
    assert _read(tmp_path) == []
    selector.write_bytes(b"new\0")
    assert _read(tmp_path) == []
    if hasattr(os, "getuid") and os.getuid() != 0:
        selector.write_bytes(b"new\n")
        suite.chmod(0o600)
        try:
            assert _read(tmp_path) == []
        finally:
            suite.chmod(0o700)
    selector.write_bytes(b"legacy\n")
    assert _read(tmp_path) == ["legacy-project"]
    assert _read(tmp_path, INSTALL_DIR=default_app) == []
    indirect = tmp_path / "other-selector"
    indirect.write_bytes(b"legacy\n")
    selector.unlink()
    selector.symlink_to(indirect)
    assert _read(tmp_path) == []


@bash_only
def test_installer_preserves_explicit_and_scoped_registry_boundaries(tmp_path: Path) -> None:
    suite = tmp_path / "scoped-suite"
    alternate = tmp_path / "alternate-home"
    worktrees = tmp_path / "explicit-registry"
    explicit = tmp_path / "projects-explicit.yaml"
    _projects(tmp_path / ".agent-worktrees" / "projects.yaml", "legacy-project")
    _projects(suite / "registry" / "projects.yaml", "scoped-project")
    _projects(alternate / ".agent-worktrees" / "projects.yaml", "alternate-project")
    _projects(worktrees / "projects.yaml", "directory-project")
    _projects(explicit, "explicit-project")
    scoped = str(suite / "apps" / "agent-dispatch")
    assert _read(tmp_path, INSTALL_DIR=scoped) == ["scoped-project"]
    assert _read(tmp_path, INSTALL_DIR=scoped + "//") == ["scoped-project"]
    assert _read(tmp_path, INSTALL_DIR=scoped.replace("/apps/", "/apps/./")) == ["scoped-project"]
    assert _read(tmp_path, INSTALL_DIR=scoped + "/.") == ["scoped-project"]
    assert _read(tmp_path, INSTALL_DIR=scoped + "/../agent-dispatch") == []
    assert _read(tmp_path, AGENT_HOME=str(alternate)) == ["alternate-project"]
    assert _read(tmp_path, AGENT_HOME=str(alternate), INSTALL_DIR=scoped) == ["alternate-project"]
    assert _read(tmp_path, AGENT_HOME=f"{tmp_path}/.", INSTALL_DIR=scoped) == ["scoped-project"]
    assert _read(tmp_path, INSTALL_DIR=scoped, COPILOT_EXTENSIONS_CONTEXT="cell") == []
    assert _read(tmp_path, AGENT_WORKTREES_HOME=str(worktrees)) == ["directory-project"]
    assert _read(
        tmp_path, AGENT_WORKTREES_HOME=str(worktrees),
        AGENT_WORKTREES_PROJECTS_YAML=str(explicit),
    ) == ["explicit-project"]
    scoped_projects = suite / "registry" / "projects.yaml"
    scoped_projects.unlink()
    scoped_projects.symlink_to(explicit)
    assert _read(tmp_path, INSTALL_DIR=scoped) == []
    assert _read(tmp_path, AGENT_WORKTREES_PROJECTS_YAML=str(scoped_projects)) == [
        "explicit-project",
    ]
    assert not _read(tmp_path, AGENT_WORKTREES_PROJECTS_YAML=str(explicit.with_suffix(".absent")))


def _ps_helper(home: Path, name: str, **env: str) -> list[str]:
    env_clean = {key: value for key, value in os.environ.items()
                 if not key.startswith(("AGENT_", "COPILOT_EXTENSIONS_"))}
    installer = str(SCRIPTS / "install.ps1").replace("'", "''")
    body = f"""
$ErrorActionPreference='Stop'
Set-StrictMode -Version 2
$InstallDir=$env:INSTALL_DIR
$tokens=$null; $errors=$null
$ast=[Management.Automation.Language.Parser]::ParseFile(
    '{installer}',[ref]$tokens,[ref]$errors)
if ($errors.Count) {{ throw ($errors | Out-String) }}
$names=@('Get-DispatchRegistryPathKey','Get-DispatchOrdinaryEntry','Get-DispatchWorktreesFootprint',
    'Get-DispatchWorktreesProfile','Get-DispatchSelectedWorktreesRegistry',
    'Get-AdoptedProjects','Invoke-DispatchWorktreesMachineQuery','Get-DispatchWorktreesMachine')
foreach ($name in $names) {{
    $item=$ast.Find({{param($node)
        $node -is [Management.Automation.Language.FunctionDefinitionAst] -and
        $node.Name -eq $name}},$true)
    if (-not $item) {{ throw "missing helper: $name" }}
    . ([scriptblock]::Create($item.Extent.Text))
}}
{name}
"""
    script = home / "registry-fixture.ps1"
    script.write_text(body, encoding="utf-8")
    result = subprocess.run(
        [SHELL or "", "-NoProfile", "-NonInteractive", "-File", str(script)],
        capture_output=True, check=True, text=True, timeout=20, cwd=home,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        env={**env_clean, "HOME": str(home), "USERPROFILE": str(home), **env},
    )
    assert not result.stderr
    return result.stdout.splitlines()


def _write_receiver(root: Path, flavor: str, identity: str, *, app: bool = True) -> Path:
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True)
    slot = root / "versions" / "1.0"
    venv = slot / ".venv" if app else slot
    if flavor == "sh":
        python = venv / "bin" / "python"
        resolver = bin_dir / "resolve-runtime.sh"
        resolver.write_text(
            '[[ "$AGENT_RT_RESOLVE_TRACE_MODE" == read-only ]] || return 1\n'
            f'AW_PY="$AGENT_RT_ROOT/versions/1.0/{".venv/" if app else ""}bin/python"\n',
            encoding="utf-8",
        )
        body = ('#!/bin/sh\nproject=direct\n[ "$4" != --project ] || project="$5"\n'
                '[ -z "${EXPECTED_HOME:-}" ] || [ "$AGENT_HOME" = "$EXPECTED_HOME" ] || exit 2\n'
                f'printf "%s:%s\\n" {identity} "$project" >> "$CALLS"\n'
                f'case "$project" in shared|{identity}-only) printf "%s\\n" {identity};;'
                ' *) exit 1;; esac\n')
    else:
        python = venv / "Scripts" / "fixture.ps1"
        resolver = bin_dir / "resolve-runtime.ps1"
        receiver = f"versions/1.0/{'.venv/' if app else ''}Scripts/fixture.ps1"
        resolver.write_text(
            "param($TraceMode)\nif ($TraceMode -ne 'read-only') { throw 'not read-only' }\n"
            "$AwFenced=$null\n"
            f"$AwPy=Join-Path $env:AGENT_RT_ROOT '{receiver}'\n",
            encoding="utf-8",
        )
        body = (
            "$project = if ($args[3] -eq '--project') { $args[4] } else { 'direct' }\n"
            "if ($env:EXPECTED_HOME -and $env:AGENT_HOME -ne $env:EXPECTED_HOME) { exit 2 }\n"
            f"[IO.File]::AppendAllText($env:CALLS, '{identity}:'+$project+\"`n\")\n"
            f"if ($project -in @('shared','{identity}-only')) {{ '{identity}'; exit 0 }}\nexit 1\n"
        )
    python.parent.mkdir(parents=True)
    python.write_text(body, encoding="utf-8")
    if flavor == "sh":
        python.chmod(0o700)
    if app:
        (slot / "application.json").write_text("{}", encoding="utf-8")
    return resolver


@pytest.mark.parametrize("flavor", [
    pytest.param("sh", marks=bash_only),
    pytest.param("ps", marks=pytest.mark.skipif(not SHELL, reason="PowerShell unavailable")),
])
def test_installer_machine_resolution_binds_executable_and_namespace(
    tmp_path: Path, flavor: str,
) -> None:
    home = tmp_path / "home"
    suite = tmp_path / "scoped"
    legacy = home / ".agent-worktrees"
    scoped = suite / "apps" / "agent-worktrees"
    scoped_registry = suite / "registry" / "projects.yaml"
    _projects(legacy / "projects.yaml", "shared", "legacy-only")
    _projects(scoped_registry, "scoped-only", "shared")
    _write_receiver(legacy, flavor, "legacy", app=False)
    resolver = _write_receiver(scoped, flavor, "scoped")
    log = tmp_path / "calls"
    install = str(suite / "apps" / "agent-dispatch") + os.sep
    helper, name = ((_shell_helper, "_worktrees_machine") if flavor == "sh" else
                    (_ps_helper, "Get-DispatchWorktreesMachine"))

    def resolve(install_dir: str = install, **env: str) -> tuple[list[str], list[str]]:
        log.write_text("", encoding="utf-8")
        observed = helper(home, name, CALLS=str(log), INSTALL_DIR=install_dir, **env)
        return observed, log.read_text(encoding="utf-8").splitlines()

    owner_source = (
        SCRIPTS.parent.parent / "agent-worktrees" / "src" / "agent_worktrees" / "app_footprint.py"
    )
    require_opt_in = runpy.run_path(str(owner_source))["_require_opt_in"]
    with pytest.raises(ValueError, match="not enabled"):
        require_opt_in(home)
    assert resolve() == ([], [])
    marker = home / ".copilot-extensions" / "install-footprint"
    marker.parent.mkdir()
    marker.write_bytes(b"new\r\n")
    require_opt_in(home)
    assert resolve() == (["scoped"], ["scoped:direct", "scoped:scoped-only"])
    _projects(scoped_registry, "shared", "scoped-only")
    assert resolve() == (["scoped"], ["scoped:direct", "scoped:shared"])
    assert resolve(AGENT_WORKTREES_HOME=str(legacy)) == (
        ["legacy"], ["legacy:direct", "legacy:shared"],
    )
    alternate = tmp_path / "alternate"
    _projects(alternate / ".agent-worktrees" / "projects.yaml", "legacy-only")
    assert resolve(AGENT_HOME=str(alternate), EXPECTED_HOME=str(alternate)) == (
        ["legacy"], ["legacy:direct", "legacy:legacy-only"],
    )
    default_suite = marker.parent
    alternate_suite = alternate / ".copilot-extensions"
    default_app = str(default_suite / "apps" / "agent-dispatch")
    _projects(default_suite / "registry" / "projects.yaml", "shared", "default-only")
    _projects(alternate_suite / "registry" / "projects.yaml", "shared", "alternate-only")
    (alternate_suite / "install-footprint").write_bytes(b"new\n")
    _write_receiver(default_suite / "apps" / "agent-worktrees", flavor, "default")
    _write_receiver(alternate_suite / "apps" / "agent-worktrees", flavor, "alternate")
    assert resolve(default_app) == (["default"], ["default:direct", "default:shared"])
    assert resolve(default_app, AGENT_HOME=str(alternate)) == (
        ["alternate"], ["alternate:direct", "alternate:shared"],
    )
    marker.write_bytes(b"legacy\n")
    assert resolve(default_app, AGENT_HOME=str(alternate)) == ([], [])
    marker.write_bytes(b"new\n")
    assert resolve(
        AGENT_WORKTREES_PROJECTS_YAML=str(scoped_registry), AGENT_WORKTREES_HOME=str(legacy),
    ) == (
        ["scoped"], ["scoped:direct", "scoped:shared"],
    )
    scoped_registry.unlink()
    assert resolve() == ([], ["scoped:direct"])
    resolver.unlink()
    assert resolve() == ([], [])


@pytest.mark.skipif(not SHELL, reason="PowerShell unavailable")
def test_powershell_registry_does_not_fall_back_on_invalid_selected_marker(tmp_path: Path) -> None:
    suite = tmp_path / ".copilot-extensions"
    _projects(tmp_path / ".agent-worktrees" / "projects.yaml", "legacy-project")
    _projects(suite / "registry" / "projects.yaml", "new-project")
    marker = suite / "install-footprint"
    default_app = str(suite / "apps" / "agent-dispatch")
    assert _ps_helper(tmp_path, "Get-AdoptedProjects") == ["legacy-project"]
    assert _ps_helper(tmp_path, "Get-AdoptedProjects", INSTALL_DIR=default_app) == []
    marker.write_bytes(b"new\r\n")
    assert _ps_helper(tmp_path, "Get-AdoptedProjects") == ["new-project"]
    marker.write_bytes(b"new\0")
    assert _ps_helper(tmp_path, "Get-AdoptedProjects") == []
    marker.write_bytes(b"legacy\n")
    assert _ps_helper(tmp_path, "Get-AdoptedProjects", INSTALL_DIR=default_app) == []


@bash_only
def test_shipped_resolver_cannot_redirect_explicit_legacy_registry_lookup(tmp_path: Path) -> None:
    legacy = tmp_path / ".agent-worktrees"
    suite = tmp_path / ".copilot-extensions"
    selected = suite / "apps" / "agent-worktrees"
    registry = legacy / "projects.yaml"
    _projects(registry, "legacy-only")
    _projects(suite / "registry" / "projects.yaml", "shared")
    resolver = _write_receiver(legacy, "sh", "legacy", app=False)
    _write_receiver(selected, "sh", "opposite")
    shipped = SCRIPTS.parent.parent / "agent-worktrees" / "scripts" / "resolve-runtime.sh"
    resolver.write_bytes(shipped.read_bytes())
    for root in (legacy, selected):
        (root / "current-version").write_text("1.0\n", encoding="ascii")
        (root / "versions" / "1.0" / ".install-complete.json").write_text(
            '{"version": "1.0", "completed_at": "fixture", "pid": 0}\n', encoding="ascii",
        )
    follow = suite / "footprint-migration"
    follow.mkdir()
    (follow / "selected.json").write_text(
        '{\n  "schema": "copilot-extensions.footprint-follow",\n  "version": 1\n}\n',
        encoding="ascii",
    )
    marker = suite / "install-footprint"
    calls = tmp_path / "calls"
    env = {"CALLS": str(calls), "AGENT_WORKTREES_PROJECTS_YAML": str(registry)}
    marker.write_bytes(b"legacy\n")
    assert _shell_helper(tmp_path, "_worktrees_machine", **env) == ["legacy"]
    calls.write_bytes(b"")
    marker.write_bytes(b"new\n")
    assert _shell_helper(tmp_path, "_worktrees_machine", **env) == []
    assert _shell_helper(tmp_path, "_worktrees_machine", HOME=f"{tmp_path}/.", **env) == []
    assert calls.read_bytes() == b""
