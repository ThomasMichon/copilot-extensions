"""Installed worktree-owner resolution under native service environments."""

from __future__ import annotations

import json
import argparse
import os
import shutil
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

import pytest
from agent_procutil import no_window_kwargs

from agent_bridge import _peer_launch, acquisition_authority as authority
from agent_bridge import session_lifecycle_cli as lifecycle
from agent_bridge import worktree_lineage as lineage
from agent_bridge._peer_launch import ContextRefused
from agent_bridge.acquisition_contract import AcquisitionRefused, AcquisitionRequest

pytestmark = pytest.mark.contract("agent_bridge.acquisition.worktree_owner")
PLUGIN = Path(__file__).resolve().parents[1]
_NATIVE_WINDOWS = os.name == "nt"
Installation = tuple[Path, Path, Mock]


def deploy_installed_layout(own: Path, shell: str) -> None:
    """Run the installer's real deployment boundary, without service actions."""
    if shell == "bash" and _NATIVE_WINDOWS:
        pytest.skip("Bash installer requires a native POSIX test host")
    scripts = PLUGIN / "scripts"
    host = shutil.which("bash" if shell == "bash" else "pwsh")
    assert host
    if shell == "bash":
        text = (scripts / "install.sh").read_text(encoding="utf-8")
        start = text.index("\ndeploy_binstub() {")
        function = text[start:text.index("\ndo_stamp()", start)]
        command = [
            host, "-c",
            "set -eu\n"
            f". {shlex.quote(str(PLUGIN.parents[1] / 'libs/installer-engine/installer-engine.sh'))}\n"
            f"SCRIPT_DIR={shlex.quote(str(scripts))}\n"
            f"INSTALL_DIR={shlex.quote(str(own))}\n"
            "PUBLISH_GLOBAL_BINSTUBS=false\n_ok() { :; }\n"
            + function + "\ndeploy_binstub\n",
        ]
    else:
        text = (scripts / "install.ps1").read_text(encoding="utf-8")
        start = text.index("\nfunction Publish-RuntimeHelperFile {")
        function = text[start:text.index("\nfunction Resolve-SnapshotInstallerEngineSource", start)]
        def quote(path: Path) -> str:
            return "'" + str(path).replace("'", "''") + "'"
        payload = own.parent / "payload"
        shutil.copytree(scripts, payload)
        harness = payload / "deploy-fixture.ps1"
        harness.write_text(
            "$ErrorActionPreference = 'Stop'\n"
            f"$InstallDir = {quote(own)}\n"
            "$publishGlobalBinstubs = $false\nfunction Write-Ok { param($message) }\n"
            + function + "\nWrite-Binstubs\n",
            encoding="utf-8",
        )
        command = [
            host, "-NoProfile", "-NonInteractive", "-File", str(harness),
        ]
    result = subprocess.run(
        command, check=False, capture_output=True, text=True, timeout=20,
        **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr


def test_native_windows_never_launches_a_bash_or_wsl_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys.modules[__name__], "_NATIVE_WINDOWS", True)
    launch = Mock()
    monkeypatch.setattr(subprocess, "run", launch)
    with pytest.raises(pytest.skip.Exception, match="native POSIX test host"):
        deploy_installed_layout(tmp_path / "bridge", "bash")
    launch.assert_not_called()


def test_windows_owner_forwards_stdio_and_exit_status(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_bridge import worktree_owner_launch as launcher

    monkeypatch.setattr(launcher, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(sys, "argv", ["launcher", "owner", "--json"])
    monkeypatch.setattr(launcher, "_legacy_worktrees_runtime_prefix", lambda root: ["peer"])
    monkeypatch.setattr(launcher, "_agent_worktrees_environment", lambda: {"SAFE": "1"})
    monkeypatch.setattr(launcher, "no_window_kwargs", lambda: {"creationflags": 0x08000000})
    call = Mock(return_value=7)
    monkeypatch.setattr(subprocess, "call", call)
    assert launcher.main() == 7
    call.assert_called_once_with(
        ["peer", "--json"], env={"SAFE": "1"},
        stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr,
        creationflags=0x08000000,
    )


@pytest.fixture(params=["bash", "powershell"])
def installation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest,
) -> Installation:
    executable = "pwsh" if request.param == "powershell" else "bash"
    if not shutil.which(executable):
        pytest.skip(f"{executable} unavailable")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    own = tmp_path / ".agent-bridge"
    deploy_installed_layout(own, request.param)
    monkeypatch.setattr(lifecycle, "_agent_bridge_owner_root", lambda: own)
    monkeypatch.setenv("PATH", "")
    which = Mock(return_value=None)
    monkeypatch.setattr(shutil, "which", which)
    peer = tmp_path / ".agent-worktrees"
    return own, peer, which


@pytest.mark.parametrize("shell", ["bash", "powershell"])
def test_installer_deploys_complete_canonical_resolver(tmp_path: Path, shell: str) -> None:
    executable = "pwsh" if shell == "powershell" else "bash"
    if not shutil.which(executable):
        pytest.skip(f"{executable} unavailable")
    own = tmp_path / "bridge"
    deploy_installed_layout(own, shell)
    for name in (
        "versioned_runtime.py", "versioned_runtime_leases.py",
        "versioned_runtime_construction.py",
        "versioned_runtime_source.py",
        "versioned_runtime_identity.py",
        "versioned_runtime_publication.py",
    ):
        assert (own / "scripts" / name).read_bytes() == (PLUGIN / "scripts" / name).read_bytes()
    result = subprocess.run(
        [sys.executable, "-I", "-c",
         "import importlib.util, pathlib, sys; "
         "p = pathlib.Path(sys.argv[1]); "
         "s = importlib.util.spec_from_file_location('installed_resolver', p); "
         "m = importlib.util.module_from_spec(s); s.loader.exec_module(m); "
         "m._runtime_component('versioned_runtime_construction'); "
         "assert m.resolve_python(p.parent.parent / 'absent') is None",
         str(own / "scripts" / "versioned_runtime.py")],
        check=False, capture_output=True, text=True, timeout=15,
        **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr


def complete_slot(peer: Path, version: str = "1.0.0", *, interpreter: bool = True) -> Path:
    slot = peer / "versions" / version
    python = slot / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    python.parent.mkdir(parents=True)
    if interpreter:
        python.write_bytes(b"interpreter fixture")
    (slot / ".install-complete.json").write_text(
        json.dumps({"version": version, "completed_at": "2026-01-01", "pid": 0}),
        encoding="utf-8",
    )
    (peer / "current-version").write_text(version, encoding="utf-8")
    return python


@pytest.mark.parametrize("code", [0, 7])
@pytest.mark.parametrize("pinned", [False, True])
def test_actual_owner_forwards_native_pipes_and_exit_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, pinned: bool,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    own = tmp_path / ".agent-bridge"
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(lifecycle, "_agent_bridge_owner_root", lambda: own)
    deploy_installed_layout(own, "powershell" if _NATIVE_WINDOWS else "bash")
    python = complete_slot(tmp_path / ".agent-worktrees", interpreter=False)
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(python.parent.parent)],
        check=True, capture_output=True, timeout=20, **no_window_kwargs(),
    )
    query = subprocess.run(
        [str(python), "-I", "-c",
         "import sysconfig; print(sysconfig.get_path('purelib'))"],
        check=True, capture_output=True, text=True, timeout=10, **no_window_kwargs(),
    )
    package = Path(query.stdout.strip()) / "agent_worktrees"
    package.mkdir()
    (package / "__main__.py").write_text(
        "import json, os, sys\n"
        "assert 'AGENT_HOME' not in os.environ\n"
        "assert 'COPILOT_PLUGIN_ROOT' not in os.environ\n"
        "print(json.dumps({'argv': sys.argv[1:], 'stdin': sys.stdin.read()}))\n"
        "print('peer stderr', file=sys.stderr)\n"
        "raise SystemExit(int(sys.argv[1]))\n",
        encoding="utf-8",
    )
    environment = {
        **os.environ, "PATH": "", "AGENT_HOME": "caller-registry",
        "COPILOT_PLUGIN_ROOT": "caller-payload",
    }
    arguments = [str(code), "argument with spaces", "unicode-\u2603"]
    payload = "stdin with spaces and unicode-\u2603\n"
    prefix = [
        sys.executable, "-I", "-X", "utf8", "-m",
        "agent_bridge.worktree_owner_launch", str(own),
    ]
    if pinned:
        slot = python.parent.parent
        bootstrap = slot / ".runtime-bootstrap"
        bootstrap.mkdir()
        for source in (PLUGIN / "scripts" / "runtime_launcher.py",
                       *(PLUGIN / "scripts").glob("versioned_runtime*.py")):
            shutil.copyfile(source, bootstrap / source.name)
        (bootstrap / "runtime-generation").write_text("1" * 32, encoding="ascii")
        marker = slot / ".install-complete.json"
        marker.write_text(json.dumps({
            **json.loads(marker.read_text()), "payload_hash": "a" * 64,
        }), encoding="utf-8")
        selected, root, selected_python = lifecycle._agent_worktrees_pinned_selection()
        assert root == tmp_path / ".agent-worktrees"
        assert selected_python == python
        prefix = list(selected)
        # The next dynamic selection is deliberately not executable.
        complete_slot(root, "2.0.0")
    result = subprocess.run(
        [*prefix, *arguments],
        env=environment, input=payload, capture_output=True, text=True,
        encoding="utf-8", timeout=15, **no_window_kwargs(),
    )
    assert result.returncode == code, result.stderr
    assert json.loads(result.stdout) == {"argv": arguments, "stdin": payload}
    assert result.stderr == "peer stderr\n"
    if pinned:
        (package.parent / "_virtualenv.pth").write_text("import _virtualenv\n", encoding="utf-8")
        (package.parent / "_virtualenv.py").write_text(
            "import os\nfrom pathlib import Path\n"
            "Path(os.environ['SITE_EXECUTION_SENTINEL']).write_text('site executed')\n",
            encoding="utf-8",
        )
        positive = tmp_path / "expected-site-execution"
        admitted = subprocess.run(
            [*prefix, *arguments],
            env={**environment, "SITE_EXECUTION_SENTINEL": str(positive)},
            input=payload, capture_output=True, text=True, encoding="utf-8",
            timeout=15, **no_window_kwargs(),
        )
        assert admitted.returncode == code, admitted.stderr
        assert positive.read_text() == "site executed"
        generation = bootstrap / "runtime-generation"
        original = marker.read_text(encoding="utf-8")
        for mutation in ("generation", "completion", "recreated-slot"):
            if mutation == "generation":
                generation.write_text("2" * 32, encoding="ascii")
            elif mutation == "completion":
                marker.write_text(json.dumps({
                    **json.loads(original), "completed_at": "2026-02-01",
                }), encoding="utf-8")
            else:
                previous = slot.with_name("original-slot-evidence")
                slot.rename(previous)
                shutil.copytree(previous, slot, symlinks=True)
                generation.write_text("3" * 32, encoding="ascii")
            sentinel = tmp_path / f"unexpected-site-{mutation}"
            refused = subprocess.run(
                [*prefix, *arguments],
                env={**environment, "SITE_EXECUTION_SENTINEL": str(sentinel)},
                input=payload, capture_output=True, text=True, encoding="utf-8",
                timeout=15, **no_window_kwargs(),
            )
            assert refused.returncode != 0 and refused.stdout == "", refused.stderr
            assert "build identity changed" in refused.stderr
            assert not sentinel.exists()
            if mutation != "recreated-slot":
                generation.write_text("1" * 32, encoding="ascii")
                marker.write_text(original, encoding="utf-8")


def test_pinned_legacy_selection_has_no_bootstrap_or_path_fallback(
    installation: Installation,
) -> None:
    _, peer, which = installation
    complete_slot(peer)
    with pytest.raises(ContextRefused, match="immutable retention bootstrap"):
        lifecycle._agent_worktrees_pinned_selection()
    which.assert_not_called()


def test_completed_installed_owner_precedes_path(installation: Installation) -> None:
    _, peer, which = installation
    complete_slot(peer)
    assert lifecycle._agent_worktrees_launch_prefix() == [
        sys.executable, "-I", "-X", "utf8", "-m", "agent_bridge.worktree_owner_launch",
        str(installation[0]),
    ]
    which.assert_not_called()
    selection = lifecycle._agent_worktrees_selection()
    assert selection is not None
    prefix, root = selection
    assert prefix == lifecycle._agent_worktrees_launch_prefix()
    assert root == peer


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["absent", "incomplete", "corrupt", "missing-interpreter"])
async def test_absent_or_uncompleted_runtime_does_not_fabricate_owner(
    installation: Installation, state: str,
) -> None:
    _, peer, which = installation
    if state != "absent":
        python = complete_slot(peer, interpreter=state != "missing-interpreter")
        if state != "missing-interpreter":
            marker = python.parent.parent / ".install-complete.json"
            marker.write_text("" if state == "incomplete" else "{}", encoding="utf-8")
    assert lifecycle._agent_worktrees_launch_prefix() is None
    which.assert_called_once_with("agent-worktrees")
    with pytest.raises(AcquisitionRefused) as error:
        await authority.worktree_command(["list", "--json"], None)
    assert error.value.code == "worktrees_unavailable"
    assert error.value.effect is None


@pytest.mark.asyncio
async def test_retired_legacy_owner_never_uses_global_command(installation: Installation) -> None:
    _, peer, which = installation
    complete_slot(peer)
    (peer / ".installation-ownership.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ContextRefused, match="installation-cell ownership"):
        lifecycle._agent_worktrees_launch_prefix()
    with pytest.raises(AcquisitionRefused) as error:
        await authority.worktree_command(["list", "--json"], None)
    assert error.value.code == "worktrees_unavailable"
    assert error.value.effect is None
    which.assert_not_called()


def test_foreign_bridge_root_cannot_resolve_legacy_owner(installation: Installation) -> None:
    own, peer, which = installation
    complete_slot(peer)
    with pytest.raises(ContextRefused, match="requires an installation context"):
        lifecycle._legacy_worktrees_runtime_prefix(own.parent / "foreign-bridge")
    which.assert_not_called()


def test_application_footprint_bridge_resolves_its_sibling_worktrees_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    deployed = tmp_path / "deployed"
    deploy_installed_layout(deployed, "powershell" if _NATIVE_WINDOWS else "bash")
    home = tmp_path / "home"
    apps = home / ".copilot-extensions" / "apps"
    own = apps / "agent-bridge"
    slot = own / "versions" / "1.0.0"
    retained = slot / ".runtime-bootstrap"
    retained.mkdir(parents=True)
    for resolver in (deployed / "scripts").glob("versioned_runtime*.py"):
        shutil.copy2(resolver, retained / resolver.name)
    peer = apps / "agent-worktrees"
    python = complete_slot(peer)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(sys, "prefix", str(slot / ".venv"))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(lifecycle, "_agent_bridge_owner_root", lambda: own)
    which = Mock(return_value=None)
    monkeypatch.setattr(shutil, "which", which)
    selection = lifecycle._agent_worktrees_runtime_selection(allow_path_fallback=False)
    assert selection is not None
    assert selection[0][-2:] == ["agent_bridge.worktree_owner_launch", str(own)]
    assert selection[1] == peer
    assert cast(list[str], lifecycle._legacy_worktrees_runtime_prefix(own))[0] == str(python)
    which.assert_not_called()
    with pytest.raises(ContextRefused, match="requires an installation context"):
        lifecycle._legacy_worktrees_owner_root(apps / "other-application")


@pytest.mark.parametrize("explicit", [False, True])
def test_cell_service_uses_validated_own_context_not_path(
    installation: Installation, monkeypatch: pytest.MonkeyPatch, explicit: bool,
) -> None:
    own, _, which = installation
    cell_own = own.parent / "marketplaces" / "test-cell" / "plugins" / "agent-bridge"
    peer = cell_own.parent / "agent-worktrees"
    peer.mkdir(parents=True)
    context = str(cell_own / "install.json")
    if explicit:
        monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", context)
    monkeypatch.setattr(lifecycle, "_agent_bridge_owner_root", lambda: cell_own)
    validated = Mock(return_value={
        "cellRoot": str(cell_own.parent.parent), "pluginRoot": str(cell_own),
    })
    launch = Mock(return_value=["validated-peer"])
    monkeypatch.setattr(_peer_launch, "validate_owner", validated)
    monkeypatch.setattr(_peer_launch, "launch_prefix", launch)
    assert lifecycle._agent_worktrees_selection() == (["validated-peer"], peer)
    validated.assert_called_once_with("agent-bridge", cell_own, context)
    launch.assert_called_once_with("agent-bridge", cell_own, context, "agent-worktrees")
    which.assert_not_called()


def test_explicit_context_refusal_remains_typed(
    installation: Installation, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", "/invalid/install.json")
    monkeypatch.setattr(
        _peer_launch, "validate_owner", Mock(side_effect=ValueError("invalid owner")),
    )
    with pytest.raises(ContextRefused, match="invalid owner"):
        lifecycle._agent_worktrees_launch_prefix()
    installation[2].assert_not_called()


def test_missing_cell_peer_never_captures_legacy_runtime(
    installation: Installation, monkeypatch: pytest.MonkeyPatch,
) -> None:
    own, peer, which = installation
    complete_slot(peer)
    cell_own = own.parent / "marketplaces" / "test-cell" / "plugins" / "agent-bridge"
    monkeypatch.setattr(lifecycle, "_agent_bridge_owner_root", lambda: cell_own)
    monkeypatch.setattr(_peer_launch, "validate_owner", Mock(return_value={
        "cellRoot": str(cell_own.parent.parent), "pluginRoot": str(cell_own),
    }))
    assert lifecycle._agent_worktrees_launch_prefix() is None
    which.assert_not_called()


@pytest.mark.asyncio
async def test_actual_installed_peer_executes_with_service_path(
    installation: Installation, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, peer, which = installation
    python = complete_slot(peer, interpreter=False)
    assert not (peer / "scripts").exists()
    slot = python.parent.parent
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(slot)],
        check=True, capture_output=True, timeout=20, **no_window_kwargs(),
    )
    query = subprocess.run(
        [str(python), "-I", "-c",
         "import sysconfig; print(sysconfig.get_path('purelib'))"],
        check=True, capture_output=True, text=True, timeout=10, **no_window_kwargs(),
    )
    package = Path(query.stdout.strip()) / "agent_worktrees"
    package.mkdir()
    (package / "__main__.py").write_text(
        "import json, os, sys\n"
        "assert 'AGENT_RT_ROOT' not in os.environ\n"
        "assert 'COPILOT_PLUGIN_ROOT' not in os.environ\n"
        "assert 'AGENT_HOME' not in os.environ\n"
        "print(json.dumps({'argv': sys.argv[1:]}))\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_RT_ROOT", str(installation[0]))
    monkeypatch.setenv("COPILOT_PLUGIN_ROOT", "/caller/payload")
    monkeypatch.setenv("AGENT_HOME", "/caller/registry")
    result = await authority.worktree_command(["list", "--json", "--fresh"], "project-a")
    assert result == {"argv": ["--project", "project-a", "list", "--json", "--fresh"]}
    which.assert_not_called()


@pytest.mark.asyncio
async def test_installed_owner_verifies_exact_record_and_independent_head(
    installation: Installation, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, peer, which = installation
    python = complete_slot(peer, interpreter=False)
    slot = python.parent.parent
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(slot)],
        check=True, capture_output=True, timeout=20, **no_window_kwargs(),
    )
    query = subprocess.run(
        [str(python), "-I", "-c",
         "import sysconfig; print(sysconfig.get_path('purelib'))"],
        check=True, capture_output=True, text=True, timeout=10, **no_window_kwargs(),
    )
    package = Path(query.stdout.strip()) / "agent_worktrees"
    package.mkdir()
    (package / "__main__.py").write_text(
        "import json, sys\n"
        "assert sys.argv[1:3] == ['--project', 'project-a']\n"
        "args = sys.argv[3:]\n"
        "if args[0] == 'record':\n"
        " assert args == ['record', '--worktree-id', 'worktree-a', '--json']\n"
        " result = {'version': 1, 'ok': True, 'worktree': {"
        "'id': 'worktree-a', 'repo': 'project-a', 'path': '/fixture', "
        "'status': 'active', 'creation_nonce': 'original-allocation', "
        "'session_count': 1, 'last_session_id': 'native-a', "
        "'execution_leg': None, 'execution_leg_opaque': False, "
        "'session_backend': None, 'session_backend_opaque': False, "
        "'sessions_indexed': True}}\n"
        "else:\n"
        " assert args == ['head-session', '--worktree-id', 'worktree-a', '--json']\n"
        " result = {'tracked': True, 'head_session': 'native-a', 'active': True, 'state': 'active'}\n"
        "print(json.dumps(result))\n",
        encoding="utf-8",
    )
    request = AcquisitionRequest.model_validate({
        "target": "task-worker", "mode": "cli", "task_id": "task-a",
        "task_generation": 0, "worktree_id": "worktree-a", "allocation": "created",
        "conversation_retired": False, "reservation_key": "reservation-a",
        "delivery_id": "delivery-a", "prompt": "Perform the assigned task",
        "project": "project-a",
    })
    row, head = await authority.verify_worktree(request)
    assert row["id"] == "worktree-a"
    assert head == "native-a"
    which.assert_not_called()


def test_handoff_check_scrubs_owner_routing(
    installation: Installation, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    complete_slot(installation[1])
    for key in (
        "AGENT_HOME", "AGENT_RT_ROOT", "AGENT_RT_PY", "COPILOT_PLUGIN_ROOT",
        "VIRTUAL_ENV", "PYTHONHOME", "PYTHONPATH", "__PYVENV_LAUNCHER__",
    ):
        monkeypatch.setenv(key, "/caller/override")
    run = Mock(return_value=subprocess.CompletedProcess([], 0, '{"findings":[]}', ""))
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(SystemExit) as error:
        lifecycle._cmd_handoff_check(argparse.Namespace(
            worktree_id="worktree-a", execute=True, json=True,
        ))
    assert error.value.code == 0
    assert run.call_args.args[0][:6] == [
        sys.executable, "-I", "-X", "utf8", "-m", "agent_bridge.worktree_owner_launch",
    ]
    env = run.call_args.kwargs["env"]
    assert "AGENT_HOME" not in env
    assert not any(key in env for key in (
        "PYTHONHOME", "PYTHONPATH", "COPILOT_PLUGIN_ROOT", "AGENT_RT_ROOT",
        "AGENT_RT_PY", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__",
    ))
    assert json.loads(capsys.readouterr().out) == {"findings": []}


def test_legacy_trampoline_rechecks_retirement_before_execution(installation: Installation) -> None:
    complete_slot(installation[1])
    prefix = lifecycle._agent_worktrees_launch_prefix()
    assert prefix
    (installation[1] / ".installation-ownership.json").write_text("{}", encoding="utf-8")
    result = subprocess.run(
        [*prefix, "list", "--json"], env=lifecycle._agent_worktrees_environment(),
        capture_output=True, text=True, timeout=15, **no_window_kwargs(),
    )
    assert result.returncode == 126
    assert "installation-cell ownership" in result.stderr
    assert not result.stdout


def test_lineage_refuses_retired_selected_owner_without_global_fallback(
    installation: Installation, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, peer, which = installation
    complete_slot(peer)
    (peer / ".installation-ownership.json").write_text("{}", encoding="utf-8")
    run = Mock(side_effect=AssertionError("refused lineage must not spawn"))
    monkeypatch.setattr(subprocess, "run", run)
    assert lineage.register_session("worktree-a", "native-a") is False
    assert lineage.link_succession("worktree-a", "native-a", "native-b") is False
    run.assert_not_called()
    which.assert_not_called()


def test_lineage_missing_selected_cell_peer_does_not_use_legacy_owner(
    installation: Installation, monkeypatch: pytest.MonkeyPatch,
) -> None:
    own, peer, which = installation
    complete_slot(peer)
    cell_own = own.parent / "marketplaces" / "test-cell" / "plugins" / "agent-bridge"
    monkeypatch.setattr(lifecycle, "_agent_bridge_owner_root", lambda: cell_own)
    monkeypatch.setattr(_peer_launch, "validate_owner", Mock(return_value={
        "cellRoot": str(cell_own.parent.parent), "pluginRoot": str(cell_own),
    }))
    run = Mock(side_effect=AssertionError("missing same-cell owner must not spawn"))
    monkeypatch.setattr(subprocess, "run", run)
    assert lineage.register_session("worktree-a", "native-a") is False
    run.assert_not_called()
    which.assert_not_called()


@pytest.mark.asyncio
async def test_context_failure_is_owner_capability_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        authority, "_agent_worktrees_launch_prefix",
        Mock(side_effect=ContextRefused("cell refused")),
    )
    with pytest.raises(AcquisitionRefused) as error:
        await authority.worktree_command(["list", "--json"], None)
    assert error.value.code == "worktrees_unavailable"
    assert error.value.effect is None


def test_elevated_start_names_its_own_token_file_without_printing_the_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_bridge import elevated, service_start_cli

    monkeypatch.setattr(elevated, "ensure_running", lambda: "secret-elevated-token")
    monkeypatch.setattr(elevated, "discovered_port", lambda: 9281)
    monkeypatch.setattr(elevated, "elevated_dir", lambda: tmp_path / "elevated")

    service_start_cli._cmd_elevated(argparse.Namespace(elevated_action="start"))

    out = capsys.readouterr().out
    assert "secret" not in out
    # The primary daemon's `agent-bridge token` is the wrong credential here.
    assert "agent-bridge token" not in out
    assert str(tmp_path / "elevated" / "auth.yaml") in out
