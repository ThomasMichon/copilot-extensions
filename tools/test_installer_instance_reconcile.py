"""Contained adapter contracts; never invoke an installer or the host registry."""

from __future__ import annotations

import importlib.util
import ast
from contextlib import ExitStack, nullcontext
from collections.abc import Callable
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from types import ModuleType, SimpleNamespace
from typing import Any, NoReturn

import pytest


REPO = Path(__file__).resolve().parents[1]
tomllib = importlib.import_module("tomllib")
ENGINE = REPO / "libs" / "installer-engine"
SPEC = importlib.util.spec_from_file_location(
    "installer_instance_adapter_tests", ENGINE / "installer_instance_reconcile.py",
)
assert SPEC and SPEC.loader
adapter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(adapter)
INSTALLERS = (
    *(
        (name, "install")
        for name in (
            "agent-bridge", "agent-codespaces", "agent-dispatch", "agent-index",
            "agent-logger", "agent-pull-requests", "agent-ssh", "agent-vault",
            "agent-worktrees",
        )
    ),
    *((name, "init") for name in ("agent-containers", "agent-mcp", "agent-machines")),
)


def _bash() -> str | None:
    if os.name != "nt":
        return shutil.which("bash")
    git = shutil.which("git")
    if git is None:
        return None
    candidate = Path(git).parent.parent / "bin" / "bash.exe"
    return str(candidate) if candidate.is_file() else None


@pytest.mark.parametrize("name,entry", INSTALLERS)
@pytest.mark.parametrize("extension", ("ps1", "sh"))
def test_every_native_installer_has_one_explicit_action_guard(
    name: str, entry: str, extension: str,
) -> None:
    text = (REPO / "plugins" / name / "scripts" / f"{entry}.{extension}").read_text()
    invocation = (
        "Invoke-InstallerInstanceReconcile -HelperRoot $PSScriptRoot -RuntimeRoot $InstallDir"
        if extension == "ps1" else 'reconcile_installer_instances "$SCRIPT_DIR" "" "$INSTALL_DIR"'
    )
    assert text.count(invocation) == (2 if name == "agent-machines" else 1)
    position = text.rindex(invocation)
    if extension == "ps1":
        prefix = text[:position]
        guard = prefix[prefix.rfind("if ($Action -in @("):]
        assert guard.startswith("if ($Action -in @(")
        actions = re.findall(r"'([a-z-]+)'", guard.split("\n")[0])
    else:
        prefix = text[:position]
        guard = prefix[prefix.rfind('case "$ACTION'):]
        actions = guard.splitlines()[1].strip().rstrip(")").split("|")
        actions = [action.split(":")[0] for action in actions]
    assert "install" in actions
    assert "provision" in actions
    assert ("cell-provision" in actions) == (name == "agent-machines")
    assert not set(actions) & {"stamp", "status", "start", "stop", "uninstall", "dev"}
    assert position > text.index("# === end install-contract:v4 self-stage ===")


def test_native_bash_adapter_has_bounded_calls_and_preserves_install_success(tmp_path: Path) -> None:
    from test_installer_reconcile_managed import prepare_adapter_assets

    shell = _bash()
    if shell is None:
        pytest.skip("native Bash unavailable (never substitute WSL)")
    helper_root = tmp_path / "helpers"
    helper_root.mkdir()
    environment = prepare_adapter_assets(helper_root, tmp_path)
    shutil.copyfile(ENGINE / "installer-instance-reconcile.sh", helper_root / "installer-instance-reconcile.sh")
    registry = tmp_path / "registry"
    registry.mkdir()
    (helper_root / "daemon_instances.sh").write_text(
        """
daemon_instance_reconcile_contract() { printf '%s\\n' 'copilot-daemon-reconcile-v1'; }
reconcile_daemon_instances() {
    [[ "$1" == 128 && "$2" == 5 && -d "$3" && "$4" == "$3" && "$5" == false ]] || return 9
    printf '%s\\n' one >> "$3/calls"
    printf '%s\\n' 'held proof-changed synthetic'
    printf '%s\\n' '[instance-gc] held: proof-changed' >&2
    return 7
}
""",
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            shell, "--noprofile", "--norc", "-c",
            '. "$1/installer-instance-reconcile.sh"; '
            'for state in fresh repeat healthy; do reconcile_installer_instances "$1" "$2" "$2"; done; '
            "printf installer-success",
            "adapter-test", str(helper_root), str(registry),
        ],
        env=environment, text=True, capture_output=True, timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "installer-success"
    assert (registry / "calls").read_text().splitlines() == ["one"] * 3
    assert result.stderr.count("held: proof-changed") == 3
    assert result.stderr.count("deferred: native-reconcile-failed") == 3


@pytest.mark.parametrize("name,entry", INSTALLERS)
def test_installer_bash_syntax(name: str, entry: str) -> None:
    shell = _bash()
    if shell is None:
        pytest.skip("native Bash unavailable (never substitute WSL)")
    result = subprocess.run(
        [shell, "--noprofile", "--norc", "-n", str(REPO / "plugins" / name / "scripts" / f"{entry}.sh")],
        text=True, capture_output=True, timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr


def test_implicit_contained_reconciliation_never_invokes_a_shell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COPILOT_EXTENSIONS_TEST_CONTAINED", "1")
    monkeypatch.setattr(
        adapter.subprocess, "run",
        lambda *args, **kwargs: pytest.fail("implicit host-registry access"),
    )
    assert adapter.reconcile_installer_instances(ENGINE)


def test_missing_runtime_scope_never_invokes_a_shell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        adapter.subprocess, "run", lambda *_a, **_k: pytest.fail("unscoped collection"),
    )
    assert adapter.reconcile_installer_instances(ENGINE, registry_root=tmp_path)
    assert "runtime-scope-unavailable" in capsys.readouterr().err


def test_legacy_native_helper_defers_without_replaying_global_collection(tmp_path: Path) -> None:
    helper_root = tmp_path / "legacy-helper"
    helper_root.mkdir()
    calls = helper_root / "must-not-collect"
    if os.name == "nt":
        text = (
            "function Invoke-DaemonInstanceReconcile { param($RegistryRoot,$Limit,$MaxSeconds)\n"
            f"[IO.File]::WriteAllText('{str(calls)}','global cleanup')\n"
            "}\n"
        )
        extension = "ps1"
    else:
        text = f'reconcile_daemon_instances() {{ printf unsafe > "{calls}"; }}\n'
        extension = "sh"
    (helper_root / f"daemon_instances.{extension}").write_text(text, encoding="utf-8")

    assert adapter.reconcile_installer_instances(
        helper_root, registry_root=tmp_path / "registry", runtime_root=tmp_path,
    )

    assert not calls.exists()


@pytest.mark.parametrize("helper_kind", ("legacy", "marker-only", "readonly-marker"))
def test_bash_rollback_cannot_reuse_inherited_native_contract(
    tmp_path: Path, helper_kind: str,
) -> None:
    shell = _bash()
    if shell is None:
        pytest.skip("native Bash unavailable (never substitute WSL)")
    helper_root = tmp_path / "rollback-helper"
    helper_root.mkdir()
    calls = tmp_path / "must-not-collect"
    legacy = 'reconcile_daemon_instances() { printf unsafe > "$FIXTURE_LEGACY_CALLS"; }\n'
    marker = (
        "daemon_instance_reconcile_contract() { "
        "printf '%s\\n' 'copilot-daemon-reconcile-v1'; }\n"
    )
    (helper_root / "daemon_instances.sh").write_text(
        marker if helper_kind == "marker-only" else legacy, encoding="utf-8",
    )
    setup = legacy if helper_kind == "marker-only" else ""
    if helper_kind == "readonly-marker":
        setup += "readonly -f daemon_instance_reconcile_contract;\n"
    command = (
        '. "$1"; . "$2/installer-instance-reconcile.sh"; ' + setup
        + 'before="$(declare -f daemon_instance_reconcile_contract; '
        'declare -f reconcile_daemon_instances)"; '
        'reconcile_installer_instances "$3" "$4" "$4"; '
        'after="$(declare -f daemon_instance_reconcile_contract; '
        'declare -f reconcile_daemon_instances)"; '
        '[[ "$before" == "$after" ]] || exit 92; printf caller-retained'
    )
    result = subprocess.run(
        [
            shell, "--noprofile", "--norc", "-c", command, "rollback-test",
            str(REPO / "libs/agent-procutil/src/agent_procutil/daemon_instances.sh"),
            str(ENGINE), str(helper_root), str(tmp_path),
        ],
        env={**os.environ, "FIXTURE_LEGACY_CALLS": calls.as_posix()},
        text=True, capture_output=True, timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr
    assert not calls.exists()
    assert result.stdout == "caller-retained"
    assert "native-contract-unavailable" in result.stderr


def test_explicit_root_and_budget_use_one_native_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def execute(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(adapter.subprocess, "run", execute)
    assert adapter.reconcile_installer_instances(
        ENGINE, registry_root=tmp_path, runtime_root=tmp_path / "installation",
    )
    assert len(calls) == 1
    argv, options = calls[0]
    assert str(tmp_path) in " ".join(argv)
    assert str(tmp_path / "installation") in " ".join(argv)
    assert options["timeout"] == 15
    assert options["stdin"] == subprocess.DEVNULL
    assert options["stdout"] == subprocess.DEVNULL
    if os.name == "nt":
        assert "-ExecutionPolicy" in argv
        ep_index = argv.index("-ExecutionPolicy")
        assert argv[ep_index + 1] == "Bypass"
        assert ep_index < argv.index("-Command")


def test_windows_adapter_passes_execution_policy_bypass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def execute(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(
        adapter, "os",
        SimpleNamespace(name="nt", environ={**os.environ, "SystemRoot": str(tmp_path / "Windows")}),
    )
    monkeypatch.setattr(adapter.subprocess, "run", execute)
    assert adapter.reconcile_installer_instances(
        ENGINE, registry_root=tmp_path / "registry", runtime_root=tmp_path / "installation",
    )
    assert len(calls) == 1
    argv = calls[0]
    ep_index = argv.index("-ExecutionPolicy")
    assert argv[ep_index + 1] == "Bypass"
    assert ep_index < argv.index("-Command")


def test_python_adapter_loads_its_own_wrapper_not_a_procutil_package_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "native-package"
    root.mkdir()
    calls: list[list[str]] = []

    def execute(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(adapter.subprocess, "run", execute)
    assert not (root / "installer-instance-reconcile.sh").exists()
    assert not (root / "installer-instance-reconcile.ps1").exists()
    assert adapter.reconcile_installer_instances(
        root, registry_root=tmp_path / "registry", runtime_root=tmp_path / "installation",
    )
    command = " ".join(calls[0])
    wrapper = ENGINE / ("installer-instance-reconcile.ps1" if os.name == "nt" else "installer-instance-reconcile.sh")
    assert str(wrapper) in command
    assert str(root) in command
    assert str(root / wrapper.name) not in command


@pytest.mark.parametrize("failure", (OSError, subprocess.TimeoutExpired))
def test_native_failure_does_not_become_install_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], failure: Any,
) -> None:
    def execute(*args: Any, **kwargs: Any) -> NoReturn:
        if failure is subprocess.TimeoutExpired:
            raise failure("native-helper", 15)
        raise failure("private error details must not be printed")

    monkeypatch.setattr(adapter.subprocess, "run", execute)
    assert not adapter.reconcile_installer_instances(
        ENGINE, registry_root=tmp_path, runtime_root=tmp_path / "installation",
    )
    diagnostic = capsys.readouterr().err
    assert "deferred: native-reconcile-failed" in diagnostic
    assert "private error details" not in diagnostic


@pytest.mark.skipif(os.name != "nt", reason="PowerShell adapter routing contract")
def test_python_adapter_invokes_binding_only_root_and_preserves_unrelated_proof(tmp_path: Path) -> None:
    helpers = tmp_path / "native-package"
    helpers.mkdir()
    registry = tmp_path / "registry"
    registry.mkdir()
    owned = registry / "owned-artifact"
    owned.write_text("owned")
    proof = registry / "unrelated-proof"
    proof.write_text("preserve")
    (helpers / "daemon_instances.ps1").write_text(
        """
function Invoke-DaemonInstanceReconcile {
    param([string]$RegistryRoot, [int]$Limit, [double]$MaxSeconds, [string]$RuntimeRoot, [bool]$Terminate)
    if ($Limit -ne 128 -or $MaxSeconds -ne 5 -or $Terminate -or -not $RuntimeRoot) { throw 'invalid bounds' }
    [IO.File]::Delete((Join-Path $RegistryRoot 'owned-artifact'))
    return @{status='settled';reason='synthetic-routing-proof';instance_id='synthetic'}
}
""",
        encoding="utf-8",
    )
    assert not (helpers / "installer-instance-reconcile.ps1").exists()
    assert adapter.reconcile_installer_instances(helpers, registry_root=registry, runtime_root=helpers)
    assert not owned.exists()
    assert proof.read_text() == "preserve"


def test_real_powershell_adapter_fresh_repeat_healthy_and_partial_outcomes(tmp_path: Path) -> None:
    shell = (
        str(Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe")
        if os.name == "nt" else shutil.which("pwsh")
    )
    if not shell:
        pytest.skip("PowerShell adapter contract host is unavailable")
    helper_root = tmp_path / "helpers"
    helper_root.mkdir()
    shutil.copyfile(ENGINE / "installer-instance-reconcile.ps1", helper_root / "installer-instance-reconcile.ps1")
    registry = tmp_path / "explicit-registry"
    registry.mkdir()
    (helper_root / "daemon_instances.ps1").write_text(
        """
function Invoke-DaemonInstanceReconcile {
    param([string]$RegistryRoot, [int]$Limit, [double]$MaxSeconds, [string]$RuntimeRoot, [bool]$Terminate)
    if ($Limit -ne 128 -or $MaxSeconds -ne 5 -or $Terminate -or -not $RuntimeRoot) { throw 'unbounded invocation' }
    [IO.File]::AppendAllText((Join-Path $RegistryRoot 'calls'), "one`n")
    $state = [IO.File]::ReadAllText((Join-Path $RegistryRoot 'state')).Trim()
    if ($state -eq 'error') { throw 'private registry error details' }
    if ($state -eq 'partial') {
        [Console]::Error.WriteLine('[instance-gc] held: proof-changed')
        return @{status='held';reason='proof-changed';instance_id='synthetic'}
    }
    return @{status='settled';reason='synthetic';instance_id='synthetic'}
}
""",
        encoding="utf-8",
    )
    quote: Callable[[object], str] = lambda value: "'" + str(value).replace("'", "''") + "'"
    command = (
        f". {quote(helper_root / 'installer-instance-reconcile.ps1')}; "
        "$global:LASTEXITCODE=37; "
        "foreach ($state in @('fresh','repeat','healthy','partial','error')) { "
        f"[IO.File]::WriteAllText({quote(registry / 'state')}, $state); "
        f"Invoke-InstallerInstanceReconcile -HelperRoot {quote(helper_root)} "
        f"-RegistryRoot {quote(registry)} -RuntimeRoot {quote(helper_root)}; "
        "if ($global:LASTEXITCODE -ne 37) { throw 'installer status changed' } }; "
        "[Console]::Out.Write('installer-success')"
    )
    result = subprocess.run(
        [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command],
        text=True, capture_output=True, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "installer-success"
    assert (registry / "calls").read_text().splitlines() == ["one"] * 5
    assert "held: proof-changed" in result.stderr
    assert "deferred: native-reconcile-failed" in result.stderr
    assert "(RuntimeException)" in result.stderr
    assert "private registry error details" not in result.stderr


@pytest.mark.skipif(os.name != "nt", reason="PowerShell native registry boundary")
def test_actual_native_missing_registry_is_readonly_and_unknown_proof_is_held(tmp_path: Path) -> None:
    helper_root = tmp_path / "helpers"
    helper_root.mkdir()
    for source in (
        ENGINE / "installer-instance-reconcile.ps1",
        REPO / "libs" / "agent-procutil" / "src" / "agent_procutil" / "daemon_instances.ps1",
        REPO / "libs" / "agent-procutil" / "src" / "agent_procutil" / "daemon_instance_runtime.pyz",
    ):
        shutil.copyfile(source, helper_root / source.name)
    registry = tmp_path / "never-created-registry"
    unknown = registry / ("a" * 32 + ".instance")
    shell = str(Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe")
    quote: Callable[[object], str] = lambda value: "'" + str(value).replace("'", "''") + "'"
    command = (
        "$ErrorActionPreference='Stop'; "
        f". {quote(helper_root / 'daemon_instances.ps1')}; "
        f". {quote(helper_root / 'installer-instance-reconcile.ps1')}; "
        "1..2 | ForEach-Object { "
        f"Invoke-InstallerInstanceReconcile -HelperRoot {quote(helper_root)} "
        f"-RegistryRoot {quote(registry)} -RuntimeRoot {quote(helper_root)} }}; "
        f"if (@(Invoke-DaemonInstanceReconcile -RegistryRoot {quote(registry)}).Count -ne 0) "
        "{ throw 'missing registry reconciliation did not complete successfully' }; "
        f"if (Test-Path -LiteralPath {quote(registry)}) {{ throw 'missing registry was created' }}; "
        f"[void][IO.Directory]::CreateDirectory({quote(registry)}); "
        f"[IO.File]::WriteAllText({quote(unknown)}, 'unowned-proof'); "
        f"Invoke-InstallerInstanceReconcile -HelperRoot {quote(helper_root)} "
        f"-RegistryRoot {quote(registry)} -RuntimeRoot {quote(helper_root)}; "
        f"$outcomes=@(Invoke-DaemonInstanceReconcile -RegistryRoot {quote(registry)}); "
        "if ($outcomes.Count -ne 1 -or $outcomes[0].status -cne 'held' -or "
        "$outcomes[0].reason -cne 'invalid-record') { throw 'held reconciliation did not complete' }; "
        f"if ([IO.File]::ReadAllText({quote(unknown)}) -cne 'unowned-proof') "
        "{ throw 'unowned proof changed' }; [Console]::Out.Write('preserved')"
    )
    result = subprocess.run(
        [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command],
        text=True, capture_output=True, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "preserved"
    assert "held" in result.stderr
    assert "native-reconcile-failed" not in result.stderr


def test_standalone_host_extras_include_admission_dependency() -> None:
    for relative, extras in (
        ("fleet-manager", ("server", "service-gateway", "dev")),
        ("services/chat", ("service",)),
    ):
        project = tomllib.loads((REPO / relative / "pyproject.toml").read_text())["project"]
        for extra in extras:
            assert any(
                item.startswith("agent-procutil")
                for item in project["optional-dependencies"][extra]
            )


@pytest.mark.parametrize("relative,uid,home", (
    ("fleet-manager/containers/gateway/Dockerfile", 10001, "/state"),
    ("services/pr/container/Dockerfile", 65532, "/data"),
))
def test_shipped_service_uid_has_a_real_owned_os_profile(relative: str, uid: int, home: str) -> None:
    recipe = (REPO / relative).read_text().replace("\\\n", " ")
    if relative.startswith("fleet-manager/"):
        assert "ARG GATEWAY_UID=10001" in recipe and "ARG GATEWAY_GID=10001" in recipe
        assert 'case "$value" in ""|0*|*[!0-9]*)' in recipe
        assert 'getent passwd "$GATEWAY_UID"' in recipe
        assert 'usermod --gid "$GATEWAY_GID" --home /state "$account"' in recipe
        assert 'install -d -m 700 -o "$GATEWAY_UID" -g "$GATEWAY_GID" /state' in recipe
        assert "USER ${GATEWAY_UID}:${GATEWAY_GID}" in recipe
    else:
        assert f"groupadd --gid {uid} " in recipe
        assert f"useradd --uid {uid} --gid {uid} --home-dir {home} --no-create-home" in recipe
        assert f"chown {uid}:{uid} {home}" in recipe
        assert f"USER {uid}:{uid}" in recipe
    assert f"HOME={home}" in recipe


@pytest.mark.parametrize("state", ("fresh", "repeat", "healthy"))
def test_manager_install_reconciles_once_before_candidate_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str,
) -> None:
    source = REPO / "worktree-manager" / "src" / "worktree_manager" / "self_install.py"
    definition = next(
        node for node in ast.parse(source.read_text()).body
        if isinstance(node, ast.FunctionDef) and node.name == "self_install"
    )
    events = []
    payload = tmp_path / "payload"

    def reconcile(root: Path, *, runtime_root: Path) -> None:
        assert root == payload / "scripts"
        assert runtime_root == tmp_path
        events.append("reconcile")

    def candidate(*args: Any, **kwargs: Any) -> Any:
        events.append("candidate")
        return nullcontext(SimpleNamespace(slot=tmp_path / "slot"))

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_TEST_CONTAINED", raising=False)
    package = ModuleType("fixture_manager")
    package.__path__ = []
    monkeypatch.setitem(sys.modules, "fixture_manager", package)
    monkeypatch.setitem(sys.modules, "installer_instance_reconcile", SimpleNamespace(
        reconcile_installer_instances=reconcile,
    ))
    monkeypatch.setitem(sys.modules, "fixture_manager.runtime_identity", SimpleNamespace(
        running_application_slot=lambda: None,
    ))
    monkeypatch.setitem(sys.modules, "fixture_manager._installation_context", SimpleNamespace(
        path_is_within=lambda *_: False, paths_equal=lambda a, b: a == b,
    ))
    namespace: dict[str, Any] = {
        "__name__": "fixture_manager.self_install", "__package__": "fixture_manager",
        "Path": Path, "SelfInstallResult": SimpleNamespace,
        "os": os, "subprocess": subprocess, "ExitStack": ExitStack,
        "running_payload_dir": lambda: payload,
        "_runtime_scripts": lambda: payload / "scripts",
        "payload_version": lambda path: "1.0",
        "version_slot": lambda version, root: root / "versions" / version,
        "current_version": lambda root: None if state == "fresh" else "1.0",
        "needs_install": lambda version, root: state == "fresh",
        "_runtime_installer": lambda: SimpleNamespace(
            candidate=candidate, _installation_custody=lambda: nullcontext(object()),
        ),
        "_copy_payload": object(),
        "_complete_candidate": lambda *args, **kwargs: SimpleNamespace(
            action="installed" if state == "fresh" else "already-current",
        ),
    }
    exec(compile(ast.Module(body=[definition], type_ignores=[]), str(source), "exec"), namespace)

    result = namespace["self_install"](payload, root=tmp_path, dry_run=False)
    assert result.action == ("installed" if state == "fresh" else "already-current")
    assert events == ["reconcile", "candidate"]


@pytest.mark.parametrize(
    "command,expected",
    (([], True), (["update"], True), (["self-install"], True), (["status"], False), (["version"], False)),
)
def test_manager_bootstrap_does_not_sweep_for_ordinary_commands(
    command: list[str], expected: bool,
) -> None:
    source = REPO / "worktree-manager" / "scripts" / "runtime_install.py"
    functions = {
        node.name: node for node in ast.parse(source.read_text()).body
        if isinstance(node, ast.FunctionDef)
    }
    policy = next(
        node for node in ast.walk(functions["main"]) if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Attribute) and target.attr == "skip_instance_reconcile"
            and isinstance(target.value, ast.Name) and target.value.id == "args"
            for target in node.targets
        )
    )
    consumer = next(
        node for node in functions["_install_payload"].body if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "reconcile" for target in node.targets)
    )
    namespace = {"command": command, "args": SimpleNamespace(skip_instance_reconcile=False)}
    exec(compile(ast.Module(body=[policy, consumer], type_ignores=[]), str(source), "exec"), namespace)
    assert namespace["reconcile"] is expected


@pytest.mark.skipif(os.name != "nt", reason="PowerShell installed-helper distribution")
def test_dtssh_installer_copies_native_binding_before_launcher_without_host_effects(
    tmp_path: Path,
) -> None:
    source = (
        REPO / "plugins" / "agent-ssh" / "transports" / "dtssh" / "scripts" / "install-host.ps1"
    ).read_text()
    resolver = source.split("function Get-DaemonInstanceHelperRoot {", 1)[1].split(
        "\nfunction Install-Shortcut {", 1,
    )[0]
    publisher = source.split("function Install-Shortcut {", 1)[1].split(
        "    Copy-Item $LauncherSrc $LauncherDst -Force", 1,
    )[0]
    helpers = tmp_path / "source"
    helpers.mkdir()
    for name in ("daemon_instances.ps1", "daemon_instance_runtime.pyz", "installer-instance-reconcile.ps1"):
        (helpers / name).write_text(f"synthetic {name}\n")
    installed = tmp_path / "installed"
    installed.mkdir()
    (installed / "unrelated-proof").write_bytes(b"preserved")
    quote: Callable[[object], str] = lambda value: "'" + str(value).replace("'", "''") + "'"
    script = helpers / "publish.ps1"
    script.write_text(
        "$ErrorActionPreference='Stop'\n"
        f"$InstallDir={quote(installed)}\n"
        "function Get-DaemonInstanceHelperRoot {" + resolver + "\n"
        "function Publish-OnlyInstanceHelpers {" + publisher + "\n}\n"
        "Publish-OnlyInstanceHelpers\nPublish-OnlyInstanceHelpers\n",
        encoding="utf-8",
    )
    shell = str(Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe")
    result = subprocess.run(
        [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(script)],
        text=True, capture_output=True, timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr
    for name in ("daemon_instances.ps1", "daemon_instance_runtime.pyz", "installer-instance-reconcile.ps1"):
        assert (installed / name).read_bytes() == (helpers / name).read_bytes()
    assert (installed / "unrelated-proof").read_bytes() == b"preserved"


@pytest.mark.skipif(os.name != "nt", reason="Windows VBS generator quoting")
def test_wsl_vbs_invokes_installed_owner_with_literal_arguments_without_launching_wsl(
    tmp_path: Path,
) -> None:
    source = (
        REPO / "plugins" / "wsl-setup" / "skills" / "setting-up-wsl" / "references" / "wsl-keepalive.ps1"
    ).read_text()
    generator = source.split("function New-KeepaliveVbs {", 1)[1].split(
        "\nfunction Publish-KeepaliveInstanceHelpers {", 1,
    )[0]
    quote: Callable[[object], str] = lambda value: "'" + str(value).replace("'", "''") + "'"
    distro = 'Ubuntu Test "quoted" & literal'
    vbs = tmp_path / "generated" / "keepalive.vbs"
    command = (
        "function New-KeepaliveVbs {" + generator + "\n"
        f"New-KeepaliveVbs -Distro {quote(distro)} -Service ssh -VbsPath {quote(vbs)}"
    )
    shell = str(Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe")
    result = subprocess.run(
        [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command],
        text=True, capture_output=True, timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr
    text = vbs.read_text(encoding="utf-16")
    run = next(line for line in text.splitlines() if line.startswith("CreateObject"))
    assert run.endswith('", 0, False')
    native_command = run.split('.Run "', 1)[1].removesuffix('", 0, False').replace('""', '"')
    import ctypes
    from ctypes import wintypes

    shell32 = getattr(ctypes, "WinDLL")("shell32", use_last_error=True)
    shell32.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    count = ctypes.c_int()
    arguments = shell32.CommandLineToArgvW(native_command, ctypes.byref(count))
    assert arguments
    try:
        argv = [arguments[index] for index in range(count.value)]
    finally:
        getattr(ctypes, "windll").kernel32.LocalFree(ctypes.cast(arguments, ctypes.c_void_p))
    assert Path(argv[0]).name == "conhost.exe"
    assert argv[1] == "--headless"
    assert Path(argv[2]).name == "powershell.exe"
    assert argv[argv.index("-File") + 1] == str(vbs.parent / "wsl-keepalive-owner.ps1")
    assert argv[argv.index("-Distro") + 1] == distro
    assert argv[argv.index("-Service") + 1] == "ssh"
    assert "wsl.exe" not in argv


def test_windows_reconcile_strips_extended_length_prefixes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert adapter._windows_shell_path(r"\\?\D:\a\_temp\ce-root\h.ps1") == r"D:\a\_temp\ce-root\h.ps1"
    assert adapter._windows_shell_path(r"\\?\UNC\server\share\dir\h.ps1") == r"\\server\share\dir\h.ps1"
    assert adapter._windows_shell_path(r"\\?\unc\server\share\dir\h.ps1") == r"\\server\share\dir\h.ps1"
    assert adapter._windows_shell_path(r"\\?\Volume{00000000}\foo") == r"\\?\Volume{00000000}\foo"
    assert adapter._windows_shell_path(r"C:\normal\path\h.ps1") == r"C:\normal\path\h.ps1"

    class _FakeExtendedPath:
        def __init__(self, raw: str) -> None:
            self._raw = raw

        @property
        def parent(self) -> "_FakeExtendedPath":
            return _FakeExtendedPath(self._raw.rsplit("\\", 1)[0])

        def resolve(self) -> "_FakeExtendedPath":
            return self

        def __truediv__(self, other: str) -> "_FakeExtendedPath":
            return _FakeExtendedPath(f"{self._raw}\\{other}")

        def is_symlink(self) -> bool:
            return False

        def is_file(self) -> bool:
            return True

        def __str__(self) -> str:
            return self._raw

    captured: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        captured.append(argv)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(adapter.os, "name", "nt")
    monkeypatch.setenv("SystemRoot", r"C:\Windows")
    monkeypatch.setattr(adapter, "__file__", r"\\?\D:\a\_temp\ce-root\versions\slot\installer_instance_reconcile.py")
    monkeypatch.setattr(adapter, "Path", lambda value: _FakeExtendedPath(str(value)))
    monkeypatch.setattr(adapter.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(adapter.subprocess, "run", fake_run)

    ok = adapter.reconcile_installer_instances(
        _FakeExtendedPath(r"\\?\D:\a\_temp\ce-root\versions\slot"),
        registry_root=_FakeExtendedPath(r"\\?\UNC\fileserver\share\registry"),
        runtime_root=_FakeExtendedPath(r"\\?\D:\a\_temp\ce-root\apps\worktree-manager"),
    )
    assert ok is True
    assert len(captured) == 1
    command = captured[0][captured[0].index("-Command") + 1]
    assert "\\\\?\\" not in command
    assert r". 'D:\a\_temp\ce-root\versions\slot\installer-instance-reconcile.ps1';" in command
    assert r"-HelperRoot 'D:\a\_temp\ce-root\versions\slot'" in command
    assert r"-RuntimeRoot 'D:\a\_temp\ce-root\apps\worktree-manager'" in command
    assert r"-RegistryRoot '\\fileserver\share\registry'" in command


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell 5.1 extended-length dot-source")
def test_windows_reconcile_from_extended_length_path_under_unrestricted_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter_dir = tmp_path / "slot"
    adapter_dir.mkdir()
    copied = adapter_dir / "installer_instance_reconcile.py"
    shutil.copyfile(ENGINE / "installer_instance_reconcile.py", copied)
    marker = tmp_path / "reconciled.txt"
    (adapter_dir / "installer-instance-reconcile.ps1").write_text(
        "function Invoke-InstallerInstanceReconcile {\n"
        "    param([string]$HelperRoot, [string]$RuntimeRoot, [string]$RegistryRoot)\n"
        f"    Set-Content -LiteralPath '{str(marker).replace(chr(39), chr(39) * 2)}' "
        '-Value "$HelperRoot|$RuntimeRoot|$RegistryRoot"\n'
        "}\n",
        encoding="utf-8",
    )
    extended_adapter = Path("\\\\?\\" + str(copied.resolve()))
    spec = importlib.util.spec_from_file_location("extended_reconcile_test", extended_adapter)
    assert spec and spec.loader
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)

    real_run = subprocess.run

    def run_unrestricted(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        idx = argv.index("-Command")
        patched = [*argv[:idx], "-ExecutionPolicy", "Unrestricted", *argv[idx:]]
        return real_run(patched, **kwargs)

    monkeypatch.setattr(loaded.subprocess, "run", run_unrestricted)
    runtime_root = tmp_path / "runtime"
    registry_root = tmp_path / "registry"
    runtime_root.mkdir()
    registry_root.mkdir()
    assert loaded.reconcile_installer_instances(
        Path("\\\\?\\" + str(adapter_dir.resolve())),
        registry_root=Path("\\\\?\\" + str(registry_root.resolve())),
        runtime_root=Path("\\\\?\\" + str(runtime_root.resolve())),
    )
    recorded = marker.read_text(encoding="utf-8").strip().split("|")
    assert recorded == [str(adapter_dir.resolve()), str(runtime_root.resolve()), str(registry_root.resolve())]
