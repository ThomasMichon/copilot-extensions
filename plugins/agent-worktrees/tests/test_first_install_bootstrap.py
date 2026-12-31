"""Guards for the fresh-session self-provisioning bootstrap."""

from __future__ import annotations

import importlib.util
import json
import os
import runpy
import shlex
import shutil
import stat
import subprocess
import sys
import uuid
import zipfile
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, NoReturn

import pytest

from agent_procutil import no_window_kwargs

PLUGIN = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.guard
_SH = shutil.which("sh")
_UV_SETTINGS = """PipInstallSettings { settings: PipSettings {
    index_locations: IndexLocations {
        flat_index: [],
    },
    exclude_newer: ExcludeNewer {
        global: None,
        package: ExcludeNewerPackage({}),
    },
}, }
"""


def _fake_uv_policy_preflight() -> str:
    """Settings queries are read-only; only admitted calls reach fake installs."""
    return f"""
if [[ "${{1:-}}" == pip && "${{2:-}}" == install ]]; then
    for argument in "$@"; do
        if [[ "$argument" == --show-settings ]]; then
            printf '%s\\n' {shlex.quote(_UV_SETTINGS)}
            exit 0
        fi
    done
    saw_cutoff=0
    saw_reinstall=0
    saw_config=0
    pending=''
    for argument in "$@"; do
        if [[ "$pending" == cutoff ]]; then
            [[ "$argument" == *Z ]] || exit 2
            saw_cutoff=1
        elif [[ "$pending" == config ]]; then
            [[ -f "$argument" && "$argument" == */inputs/uv.toml ]] || exit 2
            saw_config=1
        fi
        pending=''
        case "$argument" in
            --exclude-newer) pending=cutoff ;;
            --config-file) pending=config ;;
            --reinstall) saw_reinstall=1 ;;
        esac
    done
    [[ "$saw_cutoff$saw_reinstall$saw_config" == 111 ]] || exit 2
fi
"""


def test_fake_uv_preflight_settings_are_accepted_by_canonical_policy() -> None:
    policy = runpy.run_path(str(PLUGIN / "scripts" / "installer_dependency_policy.py"))
    admitted = policy["cutoff_arguments"](_UV_SETTINGS)
    assert admitted[0] == "--exclude-newer"
    assert admitted[1].endswith("Z")
    assert admitted[2] == "--reinstall"
    preflight = _fake_uv_policy_preflight()
    assert preflight.index("--show-settings") < preflight.index("exit 0")


def _materialize_installed_payload(payload: Path) -> None:
    """Stage the release-owned source graph without granting caller trust."""
    policy = runpy.run_path(str(payload / "scripts" / "installer_dependency_policy.py"))
    source = policy["_toml"](PLUGIN / "pyproject.toml")
    for declaration in source["tool"]["uv"]["sources"].values():
        local = (PLUGIN / declaration["path"]).resolve()
        if local.is_relative_to(PLUGIN.resolve()):
            destination = payload / declaration["path"]
            if not destination.exists():
                shutil.copytree(
                    local, destination,
                    ignore=shutil.ignore_patterns(
                        "__pycache__", "*.pyc", ".pytest_cache", "build", "dist", "*.egg-info",
                    ),
                )
    previous_path = sys.path[:]
    try:
        release = runpy.run_path(str(PLUGIN.parents[1] / "tools" / "materialize_main.py"))
        materialized = release["materialize_uv_editable_ref_into"](
            source_consumer_dir=PLUGIN,
            dest_consumer_dir=payload,
            canonical_root=PLUGIN.parents[1],
        )
    finally:
        sys.path[:] = previous_path
    assert not any(message.startswith("SKIP ") for message in materialized), materialized
    project = policy["_toml"](payload / "pyproject.toml")
    manifest = json.loads((payload / "plugin.json").read_text(encoding="utf-8"))
    assert project["project"]["name"] == manifest["name"] == "agent-worktrees"
    assert project["project"]["version"] == manifest["version"]
    owner_roots = policy["_anchor_roots"]()
    assert owner_roots == (payload.resolve(),)
    for name, declaration in project["tool"]["uv"]["sources"].items():
        assert not declaration.get("editable", False)
        library = (payload / declaration["path"]).resolve()
        assert library.is_relative_to(payload.resolve())
        assert (library / "pyproject.toml").is_file(), name
    policy["_check_project"](payload, owner_roots, set())


def test_installed_bootstrap_payload_has_release_owned_sources(tmp_path: Path) -> None:
    payload = tmp_path / "agent-worktrees"
    for relative in (
        "plugin.json", "pyproject.toml",
        "scripts/installer_dependency_policy.py", "scripts/installer_dependency_config.py",
        "scripts/installer_dependency_arguments.py", "scripts/installer_retained_content.py",
    ):
        destination = payload / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(PLUGIN / relative, destination)
    _materialize_installed_payload(payload)


def test_generated_project_binstubs_use_installed_user_commands() -> None:
    sh = (PLUGIN / "scripts" / "install.sh").read_text(encoding="utf-8")
    ps1 = (PLUGIN / "scripts" / "install.ps1").read_text(encoding="utf-8")
    sh_binstub = sh.split("deploy_binstub() {", 1)[1].split(
        "deploy_global_config()", 1
    )[0]
    ps1_binstub = ps1.split("function Deploy-Binstub {", 1)[1].split(
        "function Deploy-GlobalBinstub {", 1
    )[0]
    assert '"$LOCAL_BIN/agent-worktrees"' in sh_binstub
    assert "bin/payload/agent-worktrees" not in sh_binstub
    assert "resolve-runtime.sh" not in sh_binstub
    assert "Join-Path $LocalBin 'agent-worktrees" in ps1_binstub
    assert "bin\\payload\\agent-worktrees" not in ps1_binstub
    assert "resolve-runtime.ps1" not in ps1_binstub
    assert "last-known-good" not in sh_binstub


def test_session_start_prefers_payload_lifecycle_client_with_installed_fallback() -> None:
    hooks = json.loads((PLUGIN / "hooks.json").read_text(encoding="utf-8"))
    entries = hooks["hooks"]["sessionStart"]
    lifecycle = next(
        entry
        for entry in entries
        if "hook_client.py" in entry.get("bash", "")
    )

    assert 'r="${COPILOT_PLUGIN_ROOT:-}"' in lifecycle["bash"]
    assert 'r="$PWD"' in lifecycle["bash"]
    assert '[ -z "${COPILOT_EXTENSIONS_CONTEXT:-}" ]' in lifecycle["bash"]
    assert 's="$r/scripts/hook_client.py"' in lifecycle["bash"]
    assert 'aw_root="$HOME/.agent-worktrees"' in lifecycle["bash"]
    assert 'aw_root="$HOME/.copilot-extensions/apps/agent-worktrees"' in lifecycle["bash"]
    assert 's="$aw_root/bin/hook_client.py"' in lifecycle["bash"]
    assert "$env:COPILOT_PLUGIN_ROOT" in lifecycle["powershell"]
    assert "scripts\\hook_client.py" in lifecycle["powershell"]
    assert "[IO.Path]::Combine($env:USERPROFILE, '.agent-worktrees')" in lifecycle["powershell"]
    assert "[IO.Path]::Combine($env:USERPROFILE, '.copilot-extensions', 'apps', 'agent-worktrees')" in lifecycle["powershell"]
    assert "[IO.Path]::Combine($awRoot, 'bin', 'hook_client.py')" in lifecycle["powershell"]
    assert "bootstrap-check" not in lifecycle["powershell"]
    assert "bootstrap-check" not in lifecycle["bash"]

    client = (PLUGIN / "scripts" / "hook_client.py").read_text(encoding="utf-8")
    assert '"bootstrap-check.ps1"' not in client
    assert '"bootstrap-check.sh"' not in client


def test_bootstrap_never_stamps_payload_when_runtime_is_unprovisioned() -> None:
    sh = (PLUGIN / "scripts" / "bootstrap-check.sh").read_text(encoding="utf-8")
    ps1 = (PLUGIN / "scripts" / "bootstrap-check.ps1").read_text(encoding="utf-8")

    for text in (sh, ps1):
        assert "deploy-manifest.json" not in text
        assert "install.ps1" not in text and "install.sh" not in text


def test_bootstrap_stands_down_for_explicit_installation_context() -> None:
    sh = (PLUGIN / "scripts" / "bootstrap-check.sh").read_text(encoding="utf-8")
    ps1 = (PLUGIN / "scripts" / "bootstrap-check.ps1").read_text(encoding="utf-8")

    for text in (sh, ps1):
        assert "COPILOT_EXTENSIONS_CONTEXT" not in text
        assert ".agent-worktrees" not in text


def test_register_nudge_stands_down_before_legacy_registry_reads() -> None:
    sh = (PLUGIN / "scripts" / "register-nudge.sh").read_text(encoding="utf-8")
    ps1 = (PLUGIN / "scripts" / "register-nudge.ps1").read_text(encoding="utf-8")

    sh_exit = sh.index("if [[ -n \"${COPILOT_EXTENSIONS_CONTEXT:-}\" ]]; then\n    printf '{}'\n    exit 0\nfi")
    sh_registry = sh.index('_aw_registry="${AGENT_WORKTREES_HOME:-}"')
    assert sh_exit < sh_registry < sh.index('projects="$_aw_registry/projects.yaml"')

    ps1_exit = ps1.index("if ($env:COPILOT_EXTENSIONS_CONTEXT) {\n    [Console]::Out.Write('{}')\n    exit 0\n}")
    ps1_registry = ps1.index("$_awRegistry = Resolve-CopilotExtensionsRegistry")
    assert ps1_exit < ps1_registry < ps1.index("$projects = Join-Path $_awRegistry 'projects.yaml'")


def test_windows_binstub_resolves_complete_slots_and_serializes_provision() -> None:
    ps1 = (PLUGIN / "bin" / "agent-worktrees.ps1").read_text(encoding="utf-8")
    cmd = (PLUGIN / "bin" / "agent-worktrees.cmd").read_text(encoding="utf-8")

    assert "resolve-runtime.ps1" in ps1
    assert "System.Threading.Mutex" in ps1
    assert 'agent-worktrees.ps1" %*' in cmd
    assert "%SystemRoot%\\System32\\where.exe" in cmd
    assert "%SystemRoot%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" in cmd


def test_posix_binstub_resolves_only_active_or_complete_slots() -> None:
    sh = (PLUGIN / "bin" / "agent-worktrees").read_text(encoding="utf-8")

    assert "resolve-runtime.sh" in sh
    assert '_aw_exec_resolved "$@"' in sh


def _stub_direct_install(home: Path, dir_name: str, sentinel: str) -> Path:
    """Write a stub install.sh under a `_direct` installed-plugins layout
    (``<owner>--<repo>--<subpath-with-dashes>``, no nested agent-worktrees/
    segment) that echoes a caller-chosen sentinel, so a test can prove the
    binstub's own glob resolution located and invoked THIS specific file,
    not merely *some* install.sh."""
    scripts = home / ".copilot" / "installed-plugins" / "_direct" / dir_name / "scripts"
    scripts.mkdir(parents=True)
    install = scripts / "install.sh"
    install.write_text(f"#!/bin/sh\necho {sentinel}\nexit 0\n", encoding="utf-8")
    install.chmod(install.stat().st_mode | stat.S_IEXEC)
    return install


@pytest.mark.skipif(_SH is None, reason="POSIX sh not available")
def test_posix_binstub_self_provisions_from_a_direct_install_layout(tmp_path: Path) -> None:
    """Regression test for a direct (non-marketplace) `copilot plugin
    install <repo>:<path>` install, whose `_direct/<owner>--<repo>--
    <subpath>/` layout has no nested `agent-worktrees/` path segment --
    the marketplace-shaped glob never matches it (copilot-extensions
    issue: agent-worktrees self-provisioning binstub fails on a `_direct`
    install), silently skipping self-provisioning and falling through to a
    guaranteed-to-fail `python -m agent_worktrees` last resort."""
    home = tmp_path / "home"
    home.mkdir()
    _stub_direct_install(
        home, "SomeOwner--some-repo--plugins-agent-worktrees", "DIRECT_INSTALL_SENTINEL"
    )
    # An unrelated direct-installed plugin whose name merely contains the
    # substring "agent-worktrees" (but doesn't end with it) must never be
    # selected instead -- the glob is anchored on the trailing path segment.
    # A DISTINCT sentinel (never asserted true) proves the real installer
    # won, not merely that *some* install.sh ran.
    _stub_direct_install(
        home, "SomeOrg--agent-worktrees-extra-tool--plugins-foo", "DECOY_SENTINEL_MUST_NOT_RUN"
    )

    env = os.environ.copy()
    env["HOME"] = str(home)
    env["AGENT_WORKTREES_NO_SELFPROVISION"] = ""
    env.pop("AGENT_RT_ROOT", None)

    proc = subprocess.run(
        ["sh", str(PLUGIN / "bin" / "agent-worktrees"), "--version"],
        capture_output=True,
        text=True,
        env=env,
    )

    # install.sh's own stdout is redirected to the parent's stderr
    # (`bash "$_awinstall" provision >&2`).
    assert "DIRECT_INSTALL_SENTINEL" in proc.stderr, proc.stderr
    assert "DECOY_SENTINEL_MUST_NOT_RUN" not in proc.stderr, proc.stderr


_PWSH = shutil.which("pwsh") or shutil.which("powershell")


@pytest.mark.skipif(os.name != "nt", reason="Windows packaged entry regression")
@pytest.mark.portfolio_tier("T3")
@pytest.mark.effect("process")
@pytest.mark.effect("filesystem")
@pytest.mark.parametrize("entry", ["cmd", "powershell"])
@pytest.mark.parametrize("selection", ["absent", "same", "different"])
@pytest.mark.parametrize("installer_fails", [False, True])
def test_packaged_windows_entry_self_provisions_after_relocation(
    tmp_path: Path, entry: str, selection: str, installer_fails: bool,
) -> None:
    archive = tmp_path / "payload.zip"
    with zipfile.ZipFile(archive, "w") as output:
        for relative in (
            "plugin.json", "bin/agent-worktrees.cmd", "bin/agent-worktrees.ps1",
            "bin/agent-worktrees-update-entry.ps1",
        ):
            output.write(PLUGIN / relative, relative)
    payload = tmp_path / "relocated payload with spaces"
    with zipfile.ZipFile(archive) as source:
        source.extractall(payload)
    launcher = payload / "bin" / "agent-worktrees.ps1"
    launcher.write_text(
        launcher.read_text(encoding="utf-8").replace(
            r"Local\Copilot.AgentWorktrees.Provision",
            r"Local\Copilot.AgentWorktrees.Provision.Test." + uuid.uuid4().hex,
        ).replace(
            # Stable selection needs no retries; fail immediately on rejection.
            "[DateTime]::UtcNow.AddSeconds(120)", "[DateTime]::UtcNow",
        ),
        encoding="utf-8",
    )
    home = tmp_path / "empty home"
    home.mkdir()
    runtime = home / ".agent-worktrees"
    selected = tmp_path / "saved payload with spaces" if selection == "different" else payload
    if selection != "absent":
        runtime.mkdir()
        (runtime / "payload-dir").write_text(str(selected), encoding="utf-8")
    admission = tmp_path / "snapshot admission.py"
    admission.write_text(
        "import os, runpy, sys\n"
        "from pathlib import Path\n"
        "from types import SimpleNamespace\n"
        "driver = runpy.run_path(os.environ['FIXTURE_DRIVER'])\n"
        "snapshot = os.environ['AGENT_WORKTREES_FIRST_USE_EXPECTED_SNAPSHOT']\n"
        "args = SimpleNamespace(\n"
        "    root=Path(sys.argv[1]), payload=Path(sys.argv[2]),\n"
        "    selected_snapshot=None if snapshot == '::absent::' else Path(snapshot),\n"
        "    expect_no_snapshot=snapshot == '::absent::',\n"
        ")\n"
        "if not driver['_selected_snapshot_current'](args):\n"
        "    print('::agent-worktrees-driver-reselect::', file=sys.stderr)\n"
        "    raise SystemExit(75)\n",
        encoding="utf-8",
    )
    scripts = payload / "scripts"
    scripts.mkdir()
    # Isolate installer effects and the named mutex; retain real front-door dispatch.
    (scripts / "install.ps1").write_text(
        r"""
# agent-worktrees:first-use-driver-nonblocking-v1
param([string]$Action)
$ErrorActionPreference = 'Stop'
if ($Action -ne 'provision') { throw 'Expected lean provisioning' }
[Console]::Error.WriteLine('')
[Console]::Error.WriteLine('')
[Console]::Error.WriteLine('source-wheel-diagnostic')
$root = Join-Path $env:USERPROFILE '.agent-worktrees'
& $env:FIXTURE_PYTHON $env:FIXTURE_ADMISSION $root (Split-Path -Parent $PSScriptRoot)
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
if ($env:FIXTURE_INSTALLER_FAILS -eq '1') {
    Write-Error 'fixture installation failed' -ErrorAction Continue
    exit 23
}
$bin = Join-Path $root 'bin'
[void][IO.Directory]::CreateDirectory($bin)
[IO.File]::AppendAllText((Join-Path $root 'calls'), "$PSCommandPath`n")
$python = $env:FIXTURE_PYTHON.Replace("'", "''")
[IO.File]::WriteAllText(
    (Join-Path $bin 'resolve-runtime.ps1'), "`$AwPy = '$python'`n"
)
""",
        encoding="utf-8",
    )
    if selected != payload:
        (selected / "scripts").mkdir(parents=True)
        shutil.copy2(scripts / "install.ps1", selected / "scripts" / "install.ps1")
    module = tmp_path / "agent_worktrees"
    module.mkdir()
    (module / "__init__.py").write_text("", encoding="utf-8")
    (module / "__main__.py").write_text(
        "import json, sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8",
    )
    environment = {
        **os.environ, "USERPROFILE": str(home), "HOME": str(home),
        "FIXTURE_PYTHON": sys.executable,
        "FIXTURE_ADMISSION": str(admission),
        "FIXTURE_DRIVER": str(PLUGIN / "scripts" / "runtime_install_driver.py"),
        "FIXTURE_INSTALLER_FAILS": "1" if installer_fails else "0",
    }
    for name in (
        "AGENT_WORKTREES_NO_SELFPROVISION", "COPILOT_EXTENSIONS_CONTEXT",
        "AGENT_RT_ROOT",
    ):
        environment.pop(name, None)
    command = [str(payload / "bin" / "agent-worktrees.cmd")]
    if entry == "powershell":
        command = [
            str(Path(os.environ["SystemRoot"]) /
                "System32/WindowsPowerShell/v1.0/powershell.exe"),
            "-NoProfile", "-File", str(payload / "bin" / "agent-worktrees.ps1"),
        ]
    for invocation in range(2):
        result = subprocess.run(
            [*command, "repos", "account", "list"],
            cwd=tmp_path, env=environment, capture_output=True, text=True,
            timeout=30, **no_window_kwargs(),
        )
        assert ("source-wheel-diagnostic" in result.stderr) == (invocation == 0)
        assert "System.Management.Automation.RemoteException" not in result.stderr
        if installer_fails:
            assert result.returncode != 0
            assert "fixture installation failed" in result.stderr
            assert not (runtime / "bin" / "resolve-runtime.ps1").exists()
            return
        assert result.returncode == 0, result.stdout + result.stderr
        assert json.loads(result.stdout) == ["repos", "account", "list"]
        assert (runtime / "calls").read_text().splitlines() == [
            str(selected / "scripts" / "install.ps1")
        ]
        assert ("provisioning on first use" in result.stderr) == (invocation == 0)


@pytest.mark.skipif(_PWSH is None, reason="pwsh/powershell not available")
def test_windows_binstub_self_provisions_from_a_direct_install_layout(tmp_path: Path) -> None:
    """PowerShell counterpart of the POSIX regression test above: the
    `.ps1` binstub's own `_direct` discovery must select the intended
    installer (ending in `-agent-worktrees`) over an adjacent,
    false-positive-shaped decoy, by actually executing both discovery
    AND the selected install.ps1 -- not merely asserting a regex literal
    is present in the source."""
    home = tmp_path / "home"
    home.mkdir()

    def _stub(dir_name: str, sentinel: str) -> None:
        scripts = home / ".copilot" / "installed-plugins" / "_direct" / dir_name / "scripts"
        scripts.mkdir(parents=True)
        (scripts / "install.ps1").write_text(
            f"Write-Output '{sentinel}'\n", encoding="utf-8"
        )

    _stub("SomeOwner--some-repo--plugins-agent-worktrees", "DIRECT_INSTALL_SENTINEL")
    _stub("SomeOrg--agent-worktrees-extra-tool--plugins-foo", "DECOY_SENTINEL_MUST_NOT_RUN")

    harness = tmp_path / "harness.ps1"
    harness.write_text(
        (PLUGIN / "bin" / "agent-worktrees.ps1")
        .read_text(encoding="utf-8")
        # Exercise only the _direct discovery + invocation, never the real
        # provisioning/mutex/uv machinery below it. `& $_inst` runs the
        # selected install.ps1 directly in the CURRENT PowerShell host --
        # whichever one (pwsh or Windows PowerShell) actually invoked this
        # harness -- rather than hardcoding a `pwsh` child process that
        # would fail on a host where only `powershell.exe` is available.
        .split("if (-not ($_inst -and (Test-Path -LiteralPath $_inst))) { [Console]::Error", 1)[0]
        + "if ($_inst) { & $_inst } else { Write-Output 'NO_INSTALLER_FOUND' }\n",
        encoding="utf-8",
    )

    env = os.environ.copy()
    env["USERPROFILE"] = str(home)
    env["AGENT_WORKTREES_NO_SELFPROVISION"] = ""
    assert _PWSH is not None

    proc = subprocess.run(
        [_PWSH, "-NoProfile", "-File", str(harness)],
        capture_output=True,
        text=True,
        env=env,
    )

    assert "DIRECT_INSTALL_SENTINEL" in proc.stdout, proc.stderr
    assert "DECOY_SENTINEL_MUST_NOT_RUN" not in proc.stdout, proc.stderr


@pytest.mark.skipif(os.name != "nt" or _PWSH is None, reason="Windows PowerShell entry")
@pytest.mark.parametrize(
    "selection", ["manifest", "legacy-pointer", "runtime-bin", "runtime-bin-incomplete", "missing"],
)
def test_published_windows_binstub_finds_the_selected_terminal_host(
    tmp_path: Path, selection: str,
) -> None:
    """The user-bin copy has no sibling plugin.json; it must still hand the
    launch to the selected payload's terminal host instead of leaving Python
    resident as the parent of the Manager session, and say so when it can't."""
    home = tmp_path / "home"
    user_bin = home / ".local" / "bin"
    user_bin.mkdir(parents=True)
    shutil.copy2(PLUGIN / "bin" / "agent-worktrees-update-entry.ps1", user_bin)
    launcher = user_bin / "agent-worktrees.ps1"
    source = (PLUGIN / "bin" / "agent-worktrees.ps1").read_text(encoding="utf-8")
    predicate = "-not [Console]::IsInputRedirected"
    assert predicate in source
    # Captured test stdio is never an interactive console; force the predicate.
    launcher.write_text(source.replace(predicate, "$true"), encoding="utf-8")

    def payload(name: str) -> Path:
        root = tmp_path / name
        (root / "bin").mkdir(parents=True)
        (root / "plugin.json").write_text("{}", encoding="utf-8")
        (root / "bin" / "terminal-launch.ps1").write_text(
            "function Invoke-WorktreeTerminalLaunch {\n"
            "    param([string]$Executable, [string[]]$Arguments,\n"
            "          [string[]]$QueryArguments, [string]$Package)\n"
            f"    [Console]::Out.WriteLine('host={name} package=' + $Package)\n"
            "    & $Executable @Arguments\n"
            "}\n",
            encoding="utf-8",
        )
        return root

    runtime = home / ".agent-worktrees"
    (runtime / "bin").mkdir(parents=True)
    (runtime / "bin" / "resolve-runtime.ps1").write_text(
        "$AwPy = '" + sys.executable.replace("'", "''") + "'\n", encoding="utf-8",
    )
    if selection == "manifest":
        selected = payload("selected payload")
        (runtime / "deploy-manifest.json").write_text(json.dumps({
            "schema_version": 3,
            "source": {"path": selected.as_posix()},
            "commandBinding": {"payloadRoot": str(selected)},
        }), encoding="utf-8")
        # The retired snapshot pointer must not outrank the current binding.
        (runtime / "payload-dir").write_text(str(payload("stale snapshot")), encoding="utf-8")
    elif selection == "legacy-pointer":
        (runtime / "payload-dir").write_text(str(payload("stale snapshot")), encoding="utf-8")
    elif selection == "runtime-bin":
        absent = tmp_path / "removed-external-payload"
        (runtime / "deploy-manifest.json").write_text(json.dumps({
            "schema_version": 3,
            "source": {"path": absent.as_posix()},
            "commandBinding": {"payloadRoot": str(absent)},
        }), encoding="utf-8")
        (runtime / "scripts").mkdir(parents=True)
        (runtime / "scripts" / "daemon_instances.ps1").write_text("# stub\n", encoding="utf-8")
        (runtime / "scripts" / "daemon_instance_runtime.pyz").write_bytes(b"PK\x05\x06" + b"\x00" * 18)
        (runtime / "bin" / "terminal-launch.ps1").write_text(
            "function Invoke-WorktreeTerminalLaunch {\n"
            "    param([string]$Executable, [string[]]$Arguments,\n"
            "          [string[]]$QueryArguments, [string]$Package)\n"
            "    [Console]::Out.WriteLine('host=runtime bin package=' + $Package)\n"
            "    & $Executable @Arguments\n"
            "}\n",
            encoding="utf-8",
        )
    elif selection == "runtime-bin-incomplete":
        # Without daemon_instances.ps1 + daemon_instance_runtime.pyz, runtime-bin must not be selected.
        (runtime / "bin" / "terminal-launch.ps1").write_text(
            "function Invoke-WorktreeTerminalLaunch {\n"
            "    throw 'must not select incomplete runtime-bin host'\n"
            "}\n",
            encoding="utf-8",
        )
    module = tmp_path / "agent_worktrees"
    module.mkdir()
    (module / "__init__.py").write_text("", encoding="utf-8")
    (module / "__main__.py").write_text(
        "import json, sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8",
    )
    environment = {**os.environ, "USERPROFILE": str(home), "HOME": str(home)}
    for name in (
        "AGENT_WORKTREES_NO_SELFPROVISION", "COPILOT_EXTENSIONS_CONTEXT",
        "AGENT_RT_ROOT", "CE_TERMINAL_LAUNCH",
    ):
        environment.pop(name, None)
    assert _PWSH is not None
    result = subprocess.run(
        [_PWSH, "-NoProfile", "-File", str(launcher), "repos", "account", "list"],
        cwd=tmp_path, env=environment, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=60, **no_window_kwargs(),
    )

    assert result.returncode == 0, result.stdout + result.stderr
    lines = result.stdout.splitlines()
    assert json.loads(lines[-1]) == ["repos", "account", "list"]
    expected = {
        "manifest": ["host=selected payload package=agent_worktrees"],
        "legacy-pointer": ["host=stale snapshot package=agent_worktrees"],
        "runtime-bin": ["host=runtime bin package=agent_worktrees"],
        "runtime-bin-incomplete": [],
        "missing": [],
    }[selection]
    assert lines[:-1] == expected
    assert ("terminal launch host not found" in result.stderr) == (
        selection in {"missing", "runtime-bin-incomplete"}
    )


def test_runtime_install_publication_declares_terminal_launch_host_when_present(tmp_path: Path) -> None:
    scripts_dir = PLUGIN / "scripts"
    sys.path.insert(0, str(scripts_dir))
    try:
        import runtime_install_publication as pub
    finally:
        sys.path.pop(0)

    content = tmp_path / "payload"
    (content / "scripts").mkdir(parents=True)
    (content / "bin").mkdir(parents=True)
    for name in ("resolve-runtime.ps1", "resolve-runtime.sh", "daemon_instances.ps1"):
        (content / "scripts" / name).write_text("# stub\n", encoding="utf-8")
    (content / "scripts" / "daemon_instance_runtime.pyz").write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    (content / "bin" / "terminal-launch.ps1").write_text("# host\n", encoding="utf-8")
    root = tmp_path / "runtime"
    copies = pub.declared_copies(content, root, "resolvers", "ps1", True)
    targets = {Path(item["target"]).resolve() for item in copies}
    assert (root / "bin" / "terminal-launch.ps1").resolve() in targets
    assert (root / "scripts" / "daemon_instances.ps1").resolve() in targets
    assert (root / "scripts" / "daemon_instance_runtime.pyz").resolve() in targets

    profile = json.loads((scripts_dir / "uninstall-profile.json").read_text(encoding="utf-8"))
    assert "terminal-launch.ps1" in profile["bin_entries"]
    assert "daemon_instances.ps1" in profile["script_entries"]
    assert "daemon_instance_runtime.pyz" in profile["script_entries"]


def test_direct_posix_payload_entrypoints_are_tracked_executable() -> None:
    repo = PLUGIN.parents[1]
    paths = (
        "plugins/agent-worktrees/bin/agent-worktrees",
        "plugins/agent-worktrees/bin/payload/agent-worktrees",
    )
    result = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "--stage", "--", *paths],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        pytest.skip("Git index metadata is unavailable")
    modes = {
        line.split(maxsplit=1)[1].split("\t", maxsplit=1)[1]: line.split()[0]
        for line in result.stdout.splitlines()
    }
    assert modes == {path: "100755" for path in paths}


def test_lean_provision_deploys_runtime_resolvers() -> None:
    sh = (PLUGIN / "scripts" / "install.sh").read_text(encoding="utf-8")
    sh_provision = sh.split("    provision)", 1)[1].split("    install)", 1)[0]
    sh_deploy = sh.split("deploy_runtime_resolvers() {", 1)[1].split(
        "deploy_wrappers() {", 1
    )[0]
    assert sh_provision.index("_deploy_python_runtime || exit 1") < sh_provision.index(
        "deploy_tool_binstub"
    )
    assert "deploy_wrappers" not in sh_provision
    sh_owner = sh.split("_deploy_python_runtime() {", 1)[1].split(
        "write_deploy_manifest() {", 1
    )[0]
    assert "local publisher scope=resolvers" in sh_owner
    assert '[[ "$ACTION" != install && "$ACTION" != update ]] || scope=wrappers' in sh_owner
    assert 'mode_args+=(--frontend "$frontend")' in sh_owner
    sh_publication = sh.split("    publish-runtime-helpers)", 1)[1].split(
        "    dev|dev-release)", 1
    )[0]
    assert sh_publication.index("resolvers) deploy_runtime_resolvers || exit 1") < (
        sh_publication.index("--complete-helper-publication")
    )
    assert "resolve-runtime.ps1 resolve-runtime.sh" in sh_deploy

    ps1 = (PLUGIN / "scripts" / "install.ps1").read_text(encoding="utf-8")
    ps1_provision = ps1.split("    'provision' {", 1)[1].split(
        "    'install' {", 1
    )[0]
    ps1_deploy = ps1.split("function Deploy-RuntimeResolvers {", 1)[1].split(
        "function Deploy-Binstub {", 1
    )[0]
    assert ps1_provision.index("Deploy-PythonRuntime") < ps1_provision.index(
        "Deploy-GlobalBinstub"
    )
    assert "Deploy-Wrappers" not in ps1_provision
    ps1_owner = ps1.split("function Deploy-PythonRuntime {", 1)[1].split(
        "function Deploy-Wrappers {", 1
    )[0]
    assert "$scope = if ($Action -in @('install', 'update')) { 'wrappers' } else { 'resolvers' }" in ps1_owner
    assert "$modeArgs += @('--frontend', $frontend)" in ps1_owner
    ps1_publication = ps1.split("    'publish-runtime-helpers' {", 1)[1].split(
        "    'dev' {", 1
    )[0]
    assert ps1_publication.index("if (-not (Deploy-RuntimeResolvers))") < (
        ps1_publication.index("--complete-helper-publication")
    )
    assert "@('resolve-runtime.ps1', 'resolve-runtime.sh')" in ps1_deploy


def test_posix_context_install_bootstraps_uv_before_runtime_build() -> None:
    sh = (PLUGIN / "scripts" / "install.sh").read_text(encoding="utf-8")
    install = sh.split("    install)", 1)[1].split("    uninstall)", 1)[0]
    owner = sh.split("_deploy_python_runtime() {", 1)[1].split(
        "write_deploy_manifest() {", 1
    )[0]

    assert "if $CONTEXTUAL_INSTALL; then" in install
    assert "_deploy_python_runtime || exit 1" in install
    assert owner.index("_ensure_uv || return 1") < owner.index('"$base" -I -B')
    assert owner.index("_ensure_uv_index") < owner.index('"$base" -I -B')
    update = sh.split("    update)", 1)[1].split("    *)", 1)[0]
    assert "_deploy_python_runtime || exit 1" in update

    ps1 = (PLUGIN / "scripts" / "install.ps1").read_text(encoding="utf-8")
    ps1_update = ps1.split("    'update' {", 1)[1]
    ps1_owner = ps1.split("function Deploy-PythonRuntime {", 1)[1].split(
        "function Deploy-Wrappers {", 1
    )[0]
    assert "Deploy-PythonRuntime" in ps1_update
    invoke = ps1_owner.index("Invoke-Hidden -FilePath $base -ArgList $arguments")
    assert ps1_owner.index("Ensure-Uv") < invoke
    assert ps1_owner.index("Ensure-UvIndex") < invoke
    assert "@('-I', '-B', '-X', 'utf8', (Join-Path $ScriptDir 'runtime_install.py')" in ps1_owner


def test_context_install_revalidates_generations_before_cutover() -> None:
    sh = (PLUGIN / "scripts" / "install.sh").read_text(encoding="utf-8")
    ps1 = (PLUGIN / "scripts" / "install.ps1").read_text(encoding="utf-8")

    for generation in (
        "activationGeneration",
        "namespaceGeneration",
        "installGeneration",
    ):
        assert generation in sh
        assert generation in ps1
    assert "context_governance_unchanged" in sh
    assert "Test-ContextGovernanceUnchanged" in ps1
    owner = (PLUGIN / "scripts" / "runtime_install.py").read_text(encoding="utf-8")
    settlement = owner.split("def settle_candidate(", 1)[1]
    assert settlement.index("governance.signature() != expected_governance") < settlement.index(
        "runtime.activate(root, version"
    )
    assert settlement.index("with governance.held(timeout=wait_timeout)") < settlement.index(
        "runtime.activate(root, version"
    )
    assert ps1.index("Set-Location -LiteralPath $env:USERPROFILE") < ps1.index(
        "$validatedJson = Invoke-InstallerContextQuery"
    )
    assert sh.index('cd "$HOME"') < sh.index("__aw_validated_context=")


def test_windows_context_install_uses_shallow_staging_root() -> None:
    ps1 = (PLUGIN / "scripts" / "install.ps1").read_text(encoding="utf-8")
    context = ps1.split("if ($ContextualInstall) {", 1)[1].split(
        "# === install-contract:v4 self-stage", 1
    )[0]

    assert "[IO.Path]::GetTempPath()" in context
    assert "'copilot-extensions-install'" in context
    assert "'agent-worktrees'" in context
    assert "Join-Path $InstallDir '.install-stage'" not in context


def test_windows_context_stage_preserves_argument_boundaries() -> None:
    ps1 = (PLUGIN / "scripts" / "install.ps1").read_text(encoding="utf-8")
    context = ps1.split("if ($ContextualInstall) {", 1)[1].split(
        "# === install-contract:v4 self-stage", 1
    )[0]

    assert "[Diagnostics.ProcessStartInfo]::new()" in context
    assert "ArgumentList.Add([string]$argument)" in context
    assert "ConvertTo-NativeArgument ([string]$_)" in context
    assert "Start-Process -FilePath $hostExe" not in context
    assert "$contextStart.WorkingDirectory = $env:USERPROFILE" in context
    assert "$env:COPILOT_PLUGIN_INSTALL_STAGED -ne 'context-install'" in context
    assert "-match '/\\.copilot/installed-plugins/'" in context


def test_windows_context_stage_preserves_default_for_invalid_deadline() -> None:
    ps1 = (PLUGIN / "scripts" / "install.ps1").read_text(encoding="utf-8")
    context = ps1.split("if ($ContextualInstall) {", 1)[1].split(
        "# === install-contract:v4 self-stage", 1
    )[0]

    assert "$parsedContextDeadline = 0" in context
    assert "[ref]$parsedContextDeadline" in context
    assert "$parsedContextDeadlineOk = [int]::TryParse" in context
    assert "$contextDeadline = $parsedContextDeadline" in context
    assert "[ref]$contextDeadline" not in context


def test_posix_context_stage_reaps_child_group_before_exit() -> None:
    sh = (PLUGIN / "scripts" / "install.sh").read_text(encoding="utf-8")
    context = sh.split(
        "# A structured caller supplies both the validated context", 1
    )[1].split("# === install-contract:v4 self-stage", 1)[0]

    assert "__aw_stop_context_child()" in context
    assert 'kill -- -"$__aw_child"' in context
    assert 'wait "$__aw_child"' in context
    assert "trap '__aw_stop_context_child 143' TERM" in context
    assert 'exec "$BASH" -c "$__aw_watchdog"' in context
    assert 'cd "$__aw_staged_payload"' not in context
    assert '${COPILOT_PLUGIN_INSTALL_STAGED:-}" != context-install' in context


def test_installers_preserve_activation_during_inventory_bootstrap() -> None:
    sh = (PLUGIN / "scripts" / "install.sh").read_text(encoding="utf-8")
    ps1 = (PLUGIN / "scripts" / "install.ps1").read_text(encoding="utf-8")

    assert "-m agent_worktrees.activation_preservation" in sh
    assert "-m agent_worktrees.activation_preservation" in ps1
    assert 'resolve_executable_command_path copilot' in sh
    assert "--copilot-command-json" in ps1
    assert '"$(command -v copilot)"' not in sh
    assert "(Get-Command copilot).Source" not in ps1
    assert "copilot plugin install agent-worktrees@copilot-extensions" not in sh
    assert "copilot plugin install agent-worktrees@copilot-extensions" not in ps1


@pytest.mark.skipif(os.name != "nt", reason="Windows cmd regression")
def test_windows_binstub_survives_overlong_path(tmp_path: Path) -> None:
    cmd = tmp_path / "agent-worktrees.cmd"
    shutil.copyfile(PLUGIN / "bin" / "agent-worktrees.cmd", cmd)
    (tmp_path / "agent-worktrees.ps1").write_text(
        "Write-Output ($args -join '|')\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["PATH"] = ";".join([r"C:\missing"] * 1000)

    proc = subprocess.run(
        [os.environ["ComSpec"], "/d", "/c", str(cmd), "path-overflow"],
        capture_output=True,
        text=True,
        env=env,
    )

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "path-overflow"


@pytest.mark.skipif(os.name != "nt", reason="Windows cmd regression")
def test_windows_binstub_discovers_pwsh_by_absolute_path(tmp_path: Path) -> None:
    pwsh = shutil.which("pwsh")
    if not pwsh:
        pytest.skip("pwsh is unavailable")
    cmd = tmp_path / "agent-worktrees.cmd"
    shutil.copyfile(PLUGIN / "bin" / "agent-worktrees.cmd", cmd)
    (tmp_path / "agent-worktrees.ps1").write_text(
        "Write-Output ($args -join '|')\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["PATH"] = str(Path(pwsh).parent)

    proc = subprocess.run(
        [os.environ["ComSpec"], "/d", "/c", str(cmd), "pwsh-discovery"],
        capture_output=True,
        text=True,
        env=env,
    )

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "pwsh-discovery"


@pytest.mark.skipif(os.name != "nt", reason="Windows cmd regression")
def test_windows_stamp_reuses_immutable_version_snapshot() -> None:
    installer = (PLUGIN / "scripts" / "install.ps1").read_text(encoding="utf-8")
    stamp = installer.split("function Invoke-Stamp", 1)[1].split(
        "switch ($Action)", 1
    )[0]

    assert "if (-not (Test-Path $snapDir))" in stamp
    assert "Snapshot already stamped" in stamp
    assert "Remove-Item $snapDir" not in stamp


def _copy_bootstrap_payload(source: Path, payload: Path) -> None:
    pending: list[Future[Any]] = []
    with ThreadPoolExecutor(max_workers=16) as copies:
        def queue_copy(source: str, destination: str) -> str:
            pending.append(copies.submit(shutil.copy2, source, destination))
            return destination

        shutil.copytree(
            source,
            payload,
            copy_function=queue_copy,
            ignore=shutil.ignore_patterns(
                "__pycache__",
                "*.pyc",
                ".pytest_cache",
                ".ruff_cache",
                ".test-venvs",
                "*.egg-info",
                "build",
                "dist",
            ),
        )
        for future in pending:
            future.result()


def test_bootstrap_payload_copy_preserves_all_source_bytes_and_metadata(tmp_path: Path) -> None:
    source, payload = tmp_path / "source", tmp_path / "payload"
    (source / "nested").mkdir(parents=True)
    contents = {"bootstrap.py": b"opaque\xff\r\n", "nested/data.bin": b"\x00\x01\r\n"}
    for name, content in contents.items():
        path = source / name
        path.write_bytes(content)
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
    (source / "__pycache__").mkdir()
    (source / "__pycache__" / "ignored.pyc").write_bytes(b"stale")

    _copy_bootstrap_payload(source, payload)

    assert {path.relative_to(payload) for path in payload.rglob("*") if path.is_file()} == {
        Path(name) for name in contents
    }
    for name, content in contents.items():
        assert (source / name).read_bytes() == (payload / name).read_bytes() == content
        before, after = (source / name).stat(), (payload / name).stat()
        assert stat.S_IMODE(before.st_mode) == stat.S_IMODE(after.st_mode)
        assert before.st_mtime_ns == after.st_mtime_ns


def test_bootstrap_payload_copy_propagates_worker_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "bootstrap.py").write_bytes(b"fixture")

    def fail_copy(*args: object, **kwargs: object) -> NoReturn:
        raise OSError("fixture copy refused")

    monkeypatch.setattr(shutil, "copy2", fail_copy)
    with pytest.raises(OSError, match="fixture copy refused"):
        _copy_bootstrap_payload(source, tmp_path / "payload")


def _materialized_payload(tmp_path: Path) -> tuple[Path, Path]:
    home = tmp_path / "home"
    payload = (
        home
        / ".copilot"
        / "installed-plugins"
        / "copilot-extensions"
        / "agent-worktrees"
    )
    _copy_bootstrap_payload(PLUGIN, payload)
    repo = PLUGIN.parents[1]
    spec = importlib.util.spec_from_file_location(
        "_bootstrap_materializer", repo / "tools" / "materialize_main.py",
    )
    assert spec is not None and spec.loader is not None
    materializer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(materializer)
    log = materializer.materialize_uv_editable_ref_into(
        source_consumer_dir=PLUGIN, dest_consumer_dir=payload, canonical_root=repo,
    )
    assert not any(line.startswith("SKIP ") for line in log), log
    return home, payload


def test_bootstrap_payload_contains_closed_dependency_graph(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, payload = _materialized_payload(tmp_path)
    monkeypatch.syspath_prepend(str(payload / "scripts"))
    import installer_engine

    packages = installer_engine._package_roots(payload)
    assert payload in packages
    assert len(packages) > 1
    assert all(package.is_relative_to(payload) for package in packages)


@pytest.mark.skipif(os.name == "nt", reason="POSIX installer integration")
@pytest.mark.timeout(240)
def test_posix_lean_provision_installs_resolver_and_launchers_reenter_runtime(
    tmp_path: Path,
) -> None:
    if shutil.which("uv") is None:
        pytest.skip("native package construction requires uv")
    home, payload = _materialized_payload(tmp_path)
    env = _offline_bootstrap_env(tmp_path, home)
    env["COPILOT_PLUGIN_INSTALL_DEADLINE_SEC"] = "0"
    provision = subprocess.run(
        ["bash", str(payload / "scripts" / "install.sh"), "provision"],
        cwd=home,
        env=env,
        capture_output=True,
        text=True,
        timeout=210,
    )
    assert provision.returncode == 0, provision.stderr

    runtime_bin = home / ".agent-worktrees" / "bin"
    resolver = runtime_bin / "resolve-runtime.sh"
    assert resolver.read_bytes() == (payload / "scripts" / resolver.name).read_bytes()
    if sys.platform != "win32":
        assert resolver.stat().st_uid == os.getuid()
    assert resolver.stat().st_mode & stat.S_IXUSR

    launchers = [
        home / ".local" / "bin" / "agent-worktrees",
        payload / "bin" / "payload" / "agent-worktrees",
    ]
    for launcher in launchers:
        launched = subprocess.run(
            [str(launcher), "--version"],
            cwd=home,
            env={**env, "AGENT_WORKTREES_NO_SELFPROVISION": "1"},
            capture_output=True,
            text=True,
        )
        assert launched.returncode == 0, launched.stderr
        version = json.loads((payload / "plugin.json").read_text())["version"]
        assert launched.stdout.startswith(f"agent-worktrees {version} "), launched.stdout


@pytest.mark.skipif(os.name != "nt", reason="Windows native first-use integration")
@pytest.mark.skipif(
    os.environ.get("AGENT_WORKTREES_FIRST_USE_NATIVE") != "1",
    reason="explicit native first-use test with an approved package feed",
)
@pytest.mark.portfolio_tier("T3")
@pytest.mark.effect("network")
@pytest.mark.effect("process")
@pytest.mark.effect("filesystem")
@pytest.mark.timeout(600)
@pytest.mark.parametrize("entry", ["payload", "global"])
def test_windows_payload_first_use_stamps_and_provisions_under_driver(tmp_path: Path, entry: str) -> None:
    from urllib.parse import urlsplit
    from agent_procutil.daemon_instances import daemon_test_lifecycle
    from update_driver import core

    shell = shutil.which("powershell.exe")
    if not shell or not shutil.which("uv"):
        pytest.skip("native PowerShell and uv are required")
    index = os.environ.get("UV_DEFAULT_INDEX", "")
    parsed = urlsplit(index)
    assert parsed.scheme == "https" and parsed.hostname and not (
        parsed.username or parsed.password or parsed.query or parsed.fragment
    ), "an explicit anonymous HTTPS package index is required"
    area = tmp_path.parent / uuid.uuid4().hex[:8]
    area.mkdir()
    home, payload = _materialized_payload(area)
    if entry == "global":
        stub = payload / "bin" / "agent-worktrees.ps1"
        text = stub.read_text(encoding="utf-8")
        mutex = "Local\\Copilot.AgentWorktrees.Provision"
        assert text.count(mutex) == 1
        stub.write_text(
            text.replace(mutex, mutex + ".Test." + uuid.uuid4().hex),
            encoding="utf-8",
        )
    environment = {
        key: os.environ[key] for key in (
            "PATH", "SystemRoot", "WINDIR", "COMSPEC", "PATHEXT", "ProgramFiles", "ProgramFiles(x86)",
        ) if key in os.environ
    }
    environment.update(
        HOME=str(home), USERPROFILE=str(home), APPDATA=str(area / "appdata"),
        LOCALAPPDATA=str(area / "localappdata"), TEMP=str(area), TMP=str(area),
        UV_CACHE_DIR=str(area / "uv-cache"), UV_DEFAULT_INDEX=index,
        COPILOT_PLUGIN_ROOT=str(payload), COPILOT_EXTENSIONS_TEST_CONTAINED="0",
        PYTEST_CURRENT_TEST="isolated-worktrees-first-use", PYTHONUTF8="1",
        PYTHONDONTWRITEBYTECODE="1",
    )
    cleanup: list[Any] = []
    with daemon_test_lifecycle(
        owner="worktrees-first-use", registry_root=area / "instances", cleanup_results=cleanup,
    ) as lifecycle:
        result = subprocess.run(
            [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", str(payload / "bin" / ("payload" if entry == "payload" else "")
                          / "agent-worktrees.ps1"), "--version"],
            cwd=home, env={**environment, **lifecycle}, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=540,
            **no_window_kwargs(),
        )
    assert not [item for item in cleanup if item.status == "held"]
    requests = core.status(root=home / ".copilot-extensions" / "update-driver")
    assert isinstance(requests, tuple)
    diagnostic: list[str] = []
    for item in requests:
        if item.log_path.is_file():
            lines = item.log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            diagnostic.extend(
                line[:500] for line in lines[-120:]
                if any(word in line.lower() for word in ("error", "failed", "traceback", "timed out"))
                and not any(word in line.lower() for word in ("token", "secret", "witness", "authorization"))
            )
    assert result.returncode == 0, result.stdout + result.stderr + "\n" + "\n".join(diagnostic)
    version = json.loads((payload / "plugin.json").read_text(encoding="utf-8"))["version"]
    assert result.stdout.startswith(f"agent-worktrees {version} "), result.stdout
    runtime = home / ".agent-worktrees"
    if entry == "payload":
        snapshot = Path((runtime / "payload-dir").read_text(encoding="utf-8").strip())
        assert snapshot.is_relative_to(runtime / "snapshots")
    else:
        assert not (runtime / "payload-dir").exists()
    selected = (runtime / "current-version").read_text(encoding="utf-8").strip()
    assert (runtime / "versions" / selected / ".install-complete.json").is_file()
    assert [
        (item.spec.backend, item.spec.argv[1], item.state, item.exit_code)
        for item in requests
    ] == (
        [("engine-native-install", "stamp", "completed", 0)] if entry == "payload" else []
    ) + [("engine-native-install", "provision", "completed", 0)]


def _offline_bootstrap_env(tmp_path: Path, home: Path) -> dict[str, str]:
    prepared_cache = Path(sys.prefix) / ".bootstrap-uv-cache"
    assert prepared_cache.is_dir(), (
        "native bootstrap prerequisites are missing; prepare with "
        "tools/run-plugin-tests.py agent-worktrees --prepare-only"
    )
    cache = tmp_path / "uv-cache"
    shutil.copytree(prepared_cache, cache)
    return {
        **os.environ,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "UV_CACHE_DIR": str(cache),
        "UV_OFFLINE": "1",
    }


def test_offline_bootstrap_env_isolates_the_prepared_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    prefix = tmp_path / "prepared-venv"
    prepared_cache = prefix / ".bootstrap-uv-cache"
    prepared_cache.mkdir(parents=True)
    (prepared_cache / "metadata").write_text("prepared")
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "unrelated-cache"))
    monkeypatch.setenv("UV_OFFLINE", "0")
    fixture = tmp_path / "fixture"
    fixture.mkdir()
    home = fixture / "home"

    env = _offline_bootstrap_env(fixture, home)

    assert env["HOME"] == env["USERPROFILE"] == str(home)
    assert env["UV_OFFLINE"] == "1"
    cache = Path(env["UV_CACHE_DIR"])
    assert cache == fixture / "uv-cache"
    assert (cache / "metadata").read_text() == "prepared"
    (cache / "metadata").write_text("fixture-only")
    assert (prepared_cache / "metadata").read_text() == "prepared"


def test_offline_bootstrap_env_requires_prepared_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "unprepared-venv"))

    with pytest.raises(AssertionError, match="native bootstrap prerequisites are missing"):
        _offline_bootstrap_env(tmp_path, tmp_path / "home")


@pytest.mark.skipif(os.name == "nt", reason="POSIX installer integration")
@pytest.mark.timeout(120)
def test_posix_health_gate_rejects_namespace_package_slot(
    tmp_path: Path,
) -> None:
    _assert_posix_namespace_slot_rejected(tmp_path, stall_health_gate=False)


def _assert_posix_namespace_slot_rejected(
    tmp_path: Path, *, stall_health_gate: bool,
) -> None:
    """Reject a namespace-only package at the actual installed health boundary."""
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("native package construction requires uv")
    home, payload = _materialized_payload(tmp_path)

    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_uv = fake_bin / "uv"
    wrapper = f"""#!{sys.executable}
import os, pathlib, sys, time
if "verify_runtime_candidate" in sys.argv:
    pathlib.Path(os.environ["HEALTH_REACHED"]).write_text("reached")
    slot = pathlib.Path(__file__).parent.parent
    packages = list(slot.glob("lib/python*/site-packages/agent_worktrees"))
    assert len(packages) == 1, packages
    for name in ("__init__.py", "__main__.py"):
        (packages[0] / name).unlink()
    if os.environ["NAMESPACE_HEALTH_STALL"] == "1":
        time.sleep(120)
real = pathlib.Path(__file__).with_name("python-real")
os.execv(str(real), [str(real), *sys.argv[1:]])
"""
    fake_uv.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, subprocess, sys\n"
        f"subprocess.run([{uv!r}, *sys.argv[1:]], check=True)\n"
        "if sys.argv[1:3] == ['pip', 'install'] and '--show-settings' not in sys.argv:\n"
        "    python = pathlib.Path(sys.argv[sys.argv.index('--python') + 1])\n"
        "    python.rename(python.with_name('python-real'))\n"
        f"    python.write_text({wrapper!r})\n"
        "    python.chmod(0o755)\n",
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)

    env = _offline_bootstrap_env(tmp_path, home)
    env.update(
        {
            "PATH": f"{fake_bin}{os.pathsep}{env['PATH']}",
            "AGENT_WORKTREES_INSTALL_DEADLINE_SEC": "60",
            "NAMESPACE_HEALTH_STALL": "1" if stall_health_gate else "0",
            "HEALTH_REACHED": str(tmp_path / "health-reached"),
        }
    )
    provision = subprocess.run(
        ["bash", str(payload / "scripts" / "install.sh"), "provision"],
        cwd=home,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )

    assert provision.returncode != 0
    assert (tmp_path / "health-reached").exists(), provision.stderr
    assert (tmp_path / "health-reached").read_text() == "reached", provision.stderr
    if stall_health_gate:
        assert provision.returncode == 124, provision.stderr
        assert list((home / ".agent-worktrees" / ".install-stage").glob("*/.watchdog-fired"))
    else:
        assert "Python runtime lifecycle failed" in provision.stderr
        assert "cannot import name '__main__'" in provision.stderr

    # The broken slot must never be marked complete or activated: no
    # current-version marker, and no last-known-good pointing at it.
    install_dir = home / ".agent-worktrees"
    assert not (install_dir / "current-version").exists()
    assert not (install_dir / "last-known-good").exists()
    slots = list((install_dir / "versions").iterdir())
    assert len(slots) == 1
    slot = slots[0]
    assert not (slot / ".install-complete.json").exists()
    namespace = subprocess.run(
        [
            str(slot / "bin" / "python"),
            "-I",
            "-c",
            "import agent_worktrees; assert agent_worktrees.__file__ is None",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert namespace.returncode == 0, namespace.stderr
