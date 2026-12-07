from __future__ import annotations

from collections.abc import Callable, Iterable
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import cast

import pytest
REPO = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO / "tools" / "sync-installer-engine.py"
HUMAN_CAPABILITY_PATH = (
    REPO / "libs" / "update-telemetry" / "src" / "update_telemetry" / "capabilities.py"
)

_SPEC = importlib.util.spec_from_file_location("sync_installer_engine", MODULE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
sync_installer_engine = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(sync_installer_engine)


def _human_admission() -> Callable[[Path], bool]:
    spec = importlib.util.spec_from_file_location("native_human_capability", HUMAN_CAPABILITY_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return cast(Callable[[Path], bool], module.powershell_human_utf8_supported)

def test_human_capability_probe_does_not_require_an_installed_runtime() -> None:
    program = """
import importlib.util, pathlib, sys
spec = importlib.util.spec_from_file_location("bare_human_capability", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
assert "agent_worktrees" not in sys.modules
assert "update_telemetry" not in sys.modules
assert module.powershell_human_utf8_supported(pathlib.Path(sys.argv[2]))
"""
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", program, str(HUMAN_CAPABILITY_PATH),
         str(REPO / "plugins/agent-worktrees/scripts/install.ps1")],
        capture_output=True, text=True, timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_real_packaged_entrypoints_declare_human_output_by_source_line() -> None:
    contract = sync_installer_engine.ier
    source = REPO / "libs" / "installer-engine" / contract.HUMAN_HELPER
    supports = _human_admission()
    adopters = contract.human_output_adopters(REPO, contract.ADOPTERS)
    for name in adopters:
        script = contract.human_output_entrypoint(REPO / "plugins" / name)
        assert (script.parent / contract.HUMAN_HELPER).read_bytes() == source.read_bytes()
        # Dev tracks no digest-bound declaration; materialization generates it.
        assert not script.with_suffix(".human-output.json").exists(), name
        assert supports(script), name
        contract.human_output_declaration(script)
    declared = sync_installer_engine.materializer.validate_human_output_sources(REPO)
    assert declared == {(REPO / "plugins" / name).resolve() for name in adopters}


def test_check_cli_verifies_the_development_source_form(monkeypatch: pytest.MonkeyPatch) -> None:
    phases: list[str] = []

    def verify(*, phase: str = "materialized") -> list[str]:
        phases.append(phase)
        return []

    monkeypatch.setattr(sync_installer_engine, "verify", verify)
    monkeypatch.setattr(sys, "argv", ["sync-installer-engine.py", "--check"])
    assert sync_installer_engine.main() == 0
    assert phases == ["development"]


def test_human_capability_source_prologue_matches_the_generator() -> None:
    spec = importlib.util.spec_from_file_location("prologue_capability", HUMAN_CAPABILITY_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    contract = sync_installer_engine.ier
    assert module.HUMAN_SOURCE_PROLOGUE == (
        "$ErrorActionPreference = 'Stop'\n\n" + contract.HUMAN_PROLOGUE
    )


@pytest.mark.parametrize("case", (
    "source", "crlf", "no-helper", "loose-prologue", "two-lines", "stale-declaration",
    "bound-declaration",
))
def test_human_capability_admits_only_exact_source_or_bound_declaration(
    case: str, tmp_path: Path,
) -> None:
    contract = sync_installer_engine.ier
    supports = _human_admission()
    script = tmp_path / "install.ps1"
    prologue = "$ErrorActionPreference = 'Stop'\n\n" + contract.HUMAN_PROLOGUE
    body = {
        "loose-prologue": contract.HUMAN_PROLOGUE + "\n$ErrorActionPreference = 'Stop'\n",
        "two-lines": prologue + "\n" + contract.HUMAN_SOURCE_LINE + "\n",
    }.get(case, prologue + "\nWrite-Output 'ready'\n")
    if case == "crlf":
        body = body.replace("\n", "\r\n")
    script.write_bytes(body.encode("utf-8"))
    if case != "no-helper":
        shutil.copyfile(
            REPO / "libs" / "installer-engine" / contract.HUMAN_HELPER,
            tmp_path / contract.HUMAN_HELPER,
        )
    if case == "bound-declaration":
        script.with_suffix(".human-output.json").write_text(
            contract.human_output_json(script), encoding="utf-8",
        )
    if case == "stale-declaration":
        script.with_suffix(".human-output.json").write_text(
            contract.human_output_json(script), encoding="utf-8",
        )
        script.write_bytes(body.encode("utf-8") + b"Write-Output 'changed'\n")
    assert supports(script) is (case in {"source", "crlf", "bound-declaration"})


def test_undeclared_source_line_is_declared_and_materialized(tmp_path: Path) -> None:
    contract = sync_installer_engine.ier
    materializer = sync_installer_engine.materializer
    root = tmp_path / "repo"
    engine = root / "libs" / "installer-engine"
    engine.mkdir(parents=True)
    shutil.copyfile(REPO / "libs/installer-engine" / contract.HUMAN_HELPER, engine / contract.HUMAN_HELPER)
    sourcing, plain, malformed = (
        root / "plugins" / name for name in ("agent-bridge", "agent-ssh", "agent-vault")
    )
    prologue = "$ErrorActionPreference = 'Stop'\n\n" + contract.HUMAN_PROLOGUE + "\n"
    for consumer, text in (
        (sourcing, prologue),
        (plain, "$ErrorActionPreference = 'Stop'\n"),
        (malformed, contract.HUMAN_SOURCE_LINE + "\n"),
    ):
        (consumer / "scripts").mkdir(parents=True)
        (consumer / "scripts/install.ps1").write_text(text, encoding="utf-8")
    assert materializer.validate_human_output_sources(
        root, consumers=(sourcing, plain),
    ) == {sourcing.resolve()}
    with pytest.raises(ValueError, match="conflicting native human-output assets"):
        materializer.validate_human_output_sources(root, consumers=(malformed,))
    dest = tmp_path / "dest"
    for consumer in (sourcing, plain):
        shutil.copytree(consumer, dest / "plugins" / consumer.name)
    materializer.materialize_human_output_declarations(
        dest, canonical_root=root, human_sources=frozenset({sourcing.resolve()}),
    )
    scripts = dest / "plugins" / sourcing.name / "scripts"
    assert (scripts / contract.HUMAN_HELPER).read_bytes() == (
        engine / contract.HUMAN_HELPER
    ).read_bytes()
    assert (scripts / "install.human-output.json").read_text(encoding="utf-8") == (
        contract.human_output_json(scripts / "install.ps1")
    )
    assert not (dest / "plugins" / plain.name / "scripts/install.human-output.json").exists()
    assert not (sourcing / "scripts/install.human-output.json").exists()


@pytest.mark.parametrize("plugin", (
    "agent-mcp", "agent-machines", "agent-containers", "budget-guidance", "agent-worktrees",
))
def test_native_cleanup_ships_its_engine_and_finite_process_supervisor(plugin: str, tmp_path: Path) -> None:
    contract = sync_installer_engine.ier
    consumer = REPO / "plugins" / plugin
    assert consumer in contract.native_adopter_dirs(REPO)
    candidate = _materialized_consumer(consumer, tmp_path, contract.STANDALONE_NATIVE_FILES)
    for name in contract.STANDALONE_NATIVE_FILES:
        assert (candidate / "scripts" / name).read_bytes() == (
            REPO / "libs" / "installer-engine" / name
        ).read_bytes()


def test_native_machines_materializes_its_declared_retained_gui_bootstrap(tmp_path: Path) -> None:
    import materialize_installer_engine

    scripts = tmp_path / "plugins" / "agent-machines" / "scripts"
    scripts.mkdir(parents=True)
    log = materialize_installer_engine.materialize_derived_files(
        tmp_path, canonical_root=REPO, file_names=frozenset({"runtime_launcher.py"}),
    )
    assert not any(line.startswith("SKIP") for line in log), log
    launcher = scripts / "runtime_launcher.py"
    assert launcher.read_bytes() == (REPO / "libs" / "installer-engine" / launcher.name).read_bytes()
    assert not (tmp_path / "plugins" / "agent-containers" / "scripts" / launcher.name).exists()


def test_native_bootstrap_readers_materialize_their_managed_selector(tmp_path: Path) -> None:
    contract = sync_installer_engine.ier
    names = ("bootstrap-uv.ps1", "installer-instance-python-version.txt")
    for index, consumer in enumerate(contract.python_adopter_dirs(REPO)):
        area = tmp_path / str(index)
        area.mkdir()
        candidate = _materialized_consumer(consumer, area, names)
        for name in names:
            assert (candidate / "scripts" / name).read_bytes() == (
                REPO / "libs/installer-engine" / name
            ).read_bytes(), consumer


def _materialized_consumer(consumer: Path, tmp_path: Path, names: Iterable[str]) -> Path:
    import materialize_installer_engine as materializer

    candidate = tmp_path / consumer.name
    candidate.mkdir()
    log = materializer.materialize_derived_files(
        candidate, canonical_root=REPO, copied_consumer=(consumer, candidate),
        file_names=frozenset(names),
    )
    assert log and not any(line.startswith("SKIP") for line in log), log
    return candidate


def test_bridge_materializes_complete_bootstrap_capture_boundary(tmp_path: Path) -> None:
    consumer = REPO / "plugins" / "agent-bridge"
    names = ("bootstrap-uv.sh", "bootstrap-capture.ps1", "bootstrap-capture.exe")
    candidate = _materialized_consumer(consumer, tmp_path, names)
    for name in names:
        assert (candidate / "scripts" / name).read_bytes() == (
            REPO / "libs" / "installer-engine" / name
        ).read_bytes()


@pytest.mark.parametrize("shell", ["pwsh", "powershell"])
def test_native_deploy_manifest_can_build_without_publishing(tmp_path: Path, shell: str) -> None:
    executable = shutil.which(shell)
    if not executable:
        pytest.skip(f"{shell} unavailable")
    script = tmp_path / "manifest.ps1"
    helper = REPO / "libs/installer-engine/installer-engine.ps1"
    def quote(path: Path) -> str:
        return "'" + str(path).replace("'", "''") + "'"
    script.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        f". {quote(helper)}\n"
        "function Write-Ok { param($Message) }\n"
        "$arguments = @{\n"
        "Service='agent-logger'; Plugin='agent-logger'; VersionOverride='1.2.3'\n"
        f"InstallPath={quote(tmp_path)}; PluginPath={quote(tmp_path)}; VenvPath={quote(tmp_path / 'slot')}\n"
        "GetSourceKind={ param($Path) 'local' }\n"
        "GetGitInfo={ param($Path) @{commit='abc'; branch='dev'; dirty=$false} }\n"
        "AdditionalFields=@{preserved='value'}\n"
        "}\n"
        "$manifest = Write-DeployManifest @arguments -PassThru\n"
        f"if (Test-Path -LiteralPath {quote(tmp_path / 'deploy-manifest.json')}) "
        "{ throw 'Builder published unbound manifest' }\n"
        "Write-DeployManifest @arguments\n"
        "$manifest | ConvertTo-Json -Depth 6\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [executable, "-NoProfile", "-NonInteractive", "-File", str(script)],
        capture_output=True, text=True, timeout=20,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    built = json.loads(result.stdout)
    published = json.loads((tmp_path / "deploy-manifest.json").read_text(encoding="utf-8-sig"))
    for manifest in (built, published):
        assert manifest["source"]["version"] == "1.2.3"
        assert manifest["source"]["commit"] == "abc"
        assert manifest["preserved"] == "value"
        assert manifest["venv"] == (tmp_path / "slot").as_posix()


@pytest.mark.skipif(os.name == "nt", reason="native POSIX manifest renderer")
def test_posix_deploy_manifest_can_build_without_publishing(tmp_path: Path) -> None:
    shell = shutil.which("bash")
    if shell is None:
        pytest.skip("Bash unavailable")
    root = tmp_path / "runtime"
    root.mkdir()
    script = tmp_path / "manifest.sh"
    script.write_text(
        """set -euo pipefail
. "$1"
unset _RUNTIME_PUBLICATION_EVIDENCE
_ok() { :; }
_fail() { printf '%s\\n' "$*" >&2; }
_source_kind() { printf marketplace; }
_git_info() { printf 'abc dev false\\n'; }
_payload_hash() { printf fixture-hash; }
date() { printf '2026-01-01T00:00:00Z\\n'; }
hostname() { printf example; }
uname() { printf Linux; }
built="$(render_deploy_manifest svc plugin "$2" "$3" "$4" '"preserved":"value"' '' 1.2.3)"
if [[ -n "$(find "$2" -mindepth 1 -print -quit)" ]]; then
    printf 'Renderer wrote into the runtime root\\n' >&2
    exit 1
fi
printf '%s\\n' "$built"
write_deploy_manifest svc plugin "$2" "$3" "$4" '"preserved":"value"' '' 1.2.3
""",
        encoding="utf-8",
    )
    result = subprocess.run(
        [shell, str(script), str(REPO / "libs/installer-engine/installer-engine.sh"),
         str(root), str(tmp_path), str(root / "slot")],
        capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    built = json.loads(result.stdout)
    published = json.loads((root / "deploy-manifest.json").read_text(encoding="utf-8"))
    assert built == published
    assert built["source"]["version"] == "1.2.3"
    assert built["preserved"] == "value"


def test_diagnostics_assets_are_self_contained_canonical_projections() -> None:
    pairs = sync_installer_engine.ier.diagnostics_pairs(REPO)
    assert len(pairs) == 6
    for source, destination in pairs:
        assert destination.read_bytes() == source.read_bytes()
        assert destination.parent.name == "scripts"


@pytest.mark.parametrize("shell", ["bash", "pwsh", "powershell"])
def test_installer_action_identity_uses_existing_progress_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shell: str,
) -> None:
    if shell == "bash" and os.name == "nt":
        pytest.skip("exercise POSIX installers on a POSIX host")
    executable = shutil.which(shell)
    if not executable:
        pytest.skip(f"{shell} unavailable")
    powershell = shell != "bash"
    suffix = ".ps1" if powershell else ".sh"
    markers = {"running": "...   ", "done": "[OK]  ", "skipped": "[SKIP]"}
    helpers = (
        {"running": "Write-Step", "done": "Write-Ok", "skipped": "Write-Skip"}
        if powershell else {"running": "_step", "done": "_ok", "skipped": "_skip"}
    )
    fragments = []
    expected = []
    states = []
    for plugin in (
        "agent-dispatch", "agent-vault", "agent-pull-requests", "agent-ssh", "budget-guidance",
        "agent-bridge", "agent-index", "agent-logger",
        "agent-containers", "agent-mcp", "agent-machines",
        "agent-worktrees", "agent-codespaces",
    ):
        initializer = plugin in {"agent-containers", "agent-mcp", "agent-machines"}
        entrypoint = ("init" if initializer else "install") + suffix
        source = (REPO / "plugins" / plugin / "scripts" / entrypoint).read_text(
            encoding="utf-8",
        )
        assert re.search(
            r"""\b(?:Write-Host|echo)\s+(['"])={3,}\s+\S+\s+(?:install|init|stamp|provision)\b""",
            source,
        ) is None, plugin
        source_lines = source.splitlines()
        actions = ["install", "update"] if plugin in {"agent-dispatch", "agent-vault"} \
            else ["install"] if plugin in {
                "agent-pull-requests", "agent-ssh", "budget-guidance",
            } else []
        cases = [(state, f"{plugin} {action}") for action in actions
                 for state in ("running", "done")]
        if powershell or plugin in {
            "agent-bridge", "agent-dispatch", "agent-index", "agent-vault",
            "agent-worktrees", "agent-codespaces",
        }:
            deferred = "explicit setup" if plugin == "agent-index" else "first use"
            message = (
                "budget-guidance stamp; explicit runtime provision required" if plugin == "budget-guidance"
                else f"{plugin} stamp; runtime deferred to {deferred}"
            )
            cases.append(("running", message))
        if initializer:
            cases.append(("running", f"{plugin} init"))
        if powershell and plugin == "agent-bridge":
            cases.append(("running", f"{plugin} provision"))
        if plugin in {"agent-worktrees", "agent-codespaces"}:
            cases.extend(("running", f"{plugin} {action}") for action in ("install", "update"))
            cases.append(("running", f"{plugin} dev; explicitly claimed runtime"))
            if plugin == "agent-worktrees":
                cases.extend(("running", f"{plugin} {detail}") for detail in (
                    "dev-release; restore before releasing claim",
                    "repair; distinct runtime generation",
                    "provision; tools only, no launcher/hooks",
                ))
            else:
                cases.append(("running", f"{plugin} provision"))
        if plugin == "agent-dispatch":
            cases.append(("skipped", "agent-dispatch install (superseded by a newer concurrent build)"))
        for state, message in cases:
            helper = helpers[state]
            declaration = f"function {helper} " if powershell else helper + "()"
            fragments.append(next(
                line for line in source_lines if line.startswith(declaration)
            ))
            invocation = re.search(
                rf"^[ \t]*(?:\w+(?:-\w+)*\)[ \t]*)?"
                rf"(?P<call>{re.escape(helper)}[ \t]+(['\"]){re.escape(message)}\2)"
                rf"[ \t]*(?:;;)?[ \t]*$",
                source, re.M,
            )
            assert invocation is not None, (plugin, state, message)
            index = source_lines.index(invocation[0])
            for neighbor in source_lines[max(0, index - 1):index] + source_lines[index + 1:index + 2]:
                assert neighbor.strip() not in {"Write-Host ''", 'Write-Host ""', "echo ''", 'echo ""'}
            fragments.append(invocation["call"])
            expected.append(f"  {markers[state]} {message}")
            states.append(f"{state} {message}")
    harness = tmp_path / ("identities" + suffix)
    harness.write_text(
        ("$ErrorActionPreference = 'Stop'\n" if powershell else "set -euo pipefail\n")
        + "\n".join(fragments) + "\n", encoding="utf-8",
    )
    argv = (
        [executable, "-NoProfile", "-NonInteractive", "-File", str(harness)]
        if powershell else [executable, str(harness)]
    )
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    standalone = subprocess.run(
        argv, capture_output=True, text=True, timeout=10, check=False, creationflags=creationflags,
    )
    assert standalone.returncode == 0, standalone.stderr
    assert standalone.stderr == ""
    assert standalone.stdout.splitlines() == expected

    monkeypatch.syspath_prepend(str(REPO / "libs" / "update-telemetry" / "src"))
    from update_telemetry.human import HumanOperation, native_output

    output = io.StringIO()
    with HumanOperation("installers", stream=output) as operation:
        with native_output() as sink:
            result = subprocess.run(
                argv, stdout=sink, stderr=sink, timeout=10, check=False, creationflags=creationflags,
            )
        operation.complete("done" if result.returncode == 0 else "failed", f"exit {result.returncode}")
    assert result.returncode == 0
    lines = output.getvalue().splitlines()
    assert len(lines) == len(states) + 2, lines
    for line, message in zip(lines[1:-1], states, strict=True):
        assert re.fullmatch(
            rf"\[\d{{2}}:\d{{2}}:\d{{2}}\.\d{{3}}Z\] installers "
            rf"{re.escape(message)} \[elapsed \d+\.\d+s\]", line,
        )
    assert "installers done exit 0 [duration " in lines[-1]


@pytest.mark.parametrize("shell", ["pwsh", "powershell"])
@pytest.mark.parametrize("plugin", ["agent-worktrees", "agent-codespaces"])
def test_construction_action_progress_precedes_native_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shell: str, plugin: str,
) -> None:
    executable = shutil.which(shell)
    if not executable:
        pytest.skip(f"{shell} unavailable")
    scripts = REPO / "plugins" / plugin / "scripts"
    installer = scripts / "install.ps1"
    source = installer.read_text(encoding="utf-8")
    helper = next(line for line in source.splitlines() if line.startswith("function Write-Step "))
    if plugin == "agent-worktrees":
        utilities = (scripts / "service-utils.ps1").read_text(encoding="utf-8")
        directory_helper = re.search(
            r"^function Ensure-InstallDir \{.*?^\}", utilities, re.M | re.S,
        )
        assert directory_helper is not None
        helper += "\n" + directory_helper[0]
    fixture = tmp_path / "action.ps1"
    fixture.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        "$source = $args[0]; $Action = $args[1]\n"
        "$tokens = $null; $errors = $null\n"
        "$ast = [Management.Automation.Language.Parser]::ParseFile($source, [ref]$tokens, [ref]$errors)\n"
        "if ($errors.Count) { throw 'Installer parse failed' }\n"
        + helper + "\n"
        "function Resolve-Machine { [Console]::Error.WriteLine('prerequisite refused'); exit 23 }\n"
        "function Deploy-PythonRuntime { [Console]::Error.WriteLine('prerequisite refused'); exit 23 }\n"
        "function Deploy-Venv {\n"
        "  $expectedPython = if ([IO.Path]::DirectorySeparatorChar -eq '\\') {\n"
        "    Join-Path $script:VenvDir 'Scripts/python.exe'\n"
        "  } else { Join-Path $script:VenvDir 'bin/python' }\n"
        "  if ($script:SelectionCalls -ne 1 -or $script:SourceChecks -ne 1 -or\n"
        "      $script:SrcVersion -ne 'fixture-generation' -or\n"
        "      $script:VenvDir -ne (Join-Path $InstallDir 'versions/fixture-generation') -or\n"
        "      $script:LinkDir -ne $script:VenvDir -or\n"
        "      $script:LinkPython -ne $script:VenvPython -or\n"
        "      $script:VenvPython -ne $expectedPython) {\n"
        "    throw 'Construction did not receive the selected runtime generation'\n"
        "  }\n"
        "  [Console]::Error.WriteLine('prerequisite refused'); exit 23\n"
        "}\n"
        "function Assert-SourceRuntime { $script:SourceChecks += 1 }\n"
        "function Get-BootstrapPython { return 'fixture-python' }\n"
        "function Get-PayloadHash { return 'fixture-hash' }\n"
        "function Invoke-Hidden {\n"
        "  param([string]$FilePath, [object[]]$ArgList, [ref]$ErrorOutput)\n"
        "  $expected = @('-I','-B',(Join-Path $ScriptDir 'runtime-generation.py'),\n"
        "    '--root',$InstallDir,'--version',$SourceVersion,'--payload-hash','fixture-hash',\n"
        "    '--require-retained-helpers','--source-identity','fixture-source-identity')\n"
        "  if ($FilePath -ne 'fixture-python' -or\n"
        "      ($ArgList -join \"`0\") -ne ($expected -join \"`0\")) {\n"
        "    throw 'Unexpected runtime-generation selection invocation'\n"
        "  }\n"
        "  $script:SelectionCalls += 1; $ErrorOutput.Value = ''; $global:LASTEXITCODE = 0\n"
        "  return 'fixture-generation'\n"
        "}\n"
        "function git { $global:LASTEXITCODE = 0 }\n"
        "$InstallDir = $PSScriptRoot; $BinDir = $PSScriptRoot; $LocalBin = $PSScriptRoot\n"
        "$ContextualInstall = $true\n"
        "if ($source -like '*agent-codespaces*') {\n"
        "  $ScriptDir = $PSScriptRoot; $SourceVersion = '1.2.3'\n"
        "  $script:SourceRuntimeIdentity = 'fixture-source-identity'\n"
        "  $script:SelectionCalls = 0; $script:SourceChecks = 0\n"
        "  foreach ($name in @('Select-InstallRuntimeGeneration', 'Invoke-Install', 'Invoke-Update')) {\n"
        "    $node = $ast.Find({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] "
        "-and $n.Name -eq $name}, $true)\n"
        "    if (-not $node) { throw 'Action function missing' }\n"
        "    . ([scriptblock]::Create($node.Extent.Text))\n"
        "  }\n"
        "  switch ($Action) {\n"
        "    install { Invoke-Install }\n"
        "    update { Invoke-Update }\n"
        "    provision { Invoke-Install -RuntimeOnly }\n"
        "  }\n"
        "} else {\n"
        "  $switches = @($ast.FindAll({param($n) "
        "$n -is [Management.Automation.Language.SwitchStatementAst] "
        "-and $n.Condition.Extent.Text -eq '$Action'}, $true))\n"
        "  $clause = @($switches[-1].Clauses | Where-Object { $_.Item1.Value -eq $Action })\n"
        "  if ($clause.Count -ne 1) { throw 'Action branch missing' }\n"
        "  $body = $clause[0].Item2.Extent.Text\n"
        "  & ([scriptblock]::Create($body.Substring(1, $body.Length - 2)))\n"
        "}\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(REPO / "libs" / "update-telemetry" / "src"))
    from update_telemetry.human import HumanOperation, native_output

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    for action in ("install", "update", "provision"):
        argv = [
            executable, "-NoProfile", "-NonInteractive", "-File", str(fixture),
            str(installer), action,
        ]
        output = io.StringIO()
        with HumanOperation("installer", stream=output) as operation:
            with native_output() as sink:
                result = subprocess.run(
                    argv, stdout=sink, stderr=sink, timeout=10, check=False, creationflags=creationflags,
                )
            operation.complete("failed", f"exit {result.returncode}")
        assert result.returncode == 23, output.getvalue()
        lines = output.getvalue().splitlines()
        assert len(lines) == 4, lines
        message = f"{plugin} {action}"
        if plugin == "agent-worktrees" and action == "provision":
            message += "; tools only, no launcher/hooks"
        assert re.fullmatch(
            rf"\[\d{{2}}:\d{{2}}:\d{{2}}\.\d{{3}}Z\] installer running "
            rf"{re.escape(message)} \[elapsed \d+\.\d+s\]", lines[1],
        )
        assert "installer prerequisite refused [elapsed " in lines[2]
        assert "installer failed exit 23 [duration " in lines[3]


def _copy_real_installer_engine(root: Path) -> None:
    contract = sync_installer_engine.ier
    canonical = root / "libs" / "installer-engine"
    canonical.mkdir(parents=True)
    origin = REPO / "libs" / "installer-engine"
    extras = {
        name
        for files in (
            *contract.STANDALONE_NATIVE_EXTRA_FILES.values(),
            *contract.NATIVE_SUPPORT_FILES.values(),
        )
        for name in files
    }
    for asset in (*contract.FILES, *contract.support_files(origin), *sorted(extras)):
        destination = contract.native_source(canonical, asset)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(contract.native_source(origin, asset), destination)


def test_real_engine_fixture_retains_nested_support_assets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    contract = sync_installer_engine.ier
    origin = tmp_path / "input"
    canonical = origin / "libs" / "installer-engine"
    native_support = (
        asset for files in contract.NATIVE_SUPPORT_FILES.values() for asset in files
    )
    assets = (*contract.FILES, "nested/support.py", *native_support)
    for asset in assets:
        path = contract.native_source(canonical, asset)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"fixture {asset}\n", encoding="utf-8")
    monkeypatch.setattr(contract, "support_files", lambda _: ("nested/support.py",))
    monkeypatch.setattr(contract, "STANDALONE_NATIVE_EXTRA_FILES", {})
    monkeypatch.setattr(f"{__name__}.REPO", origin)
    destination = tmp_path / "output"
    _copy_real_installer_engine(destination)
    for asset in assets:
        assert contract.native_source(
            destination / "libs/installer-engine", asset,
        ).read_bytes() == contract.native_source(canonical, asset).read_bytes()


def _real_human_consumer(root: Path, name: str, layout: str) -> Path:
    import materialize_installer_engine

    contract = sync_installer_engine.ier
    consumer = root / "plugins" / name
    scripts = _mk_plugin_scripts(root, name)
    entrypoint = contract.human_output_entrypoint(consumer)
    for asset in (entrypoint.name, entrypoint.with_suffix(".sh").name, contract.HUMAN_HELPER):
        shutil.copyfile(REPO / "plugins" / name / "scripts" / asset, scripts / asset)
    for ext in ("ps1", "sh"):
        script = entrypoint.with_suffix(f".{ext}")
        ref = contract.find_engine_ref(script, ext)
        if ref is None:
            assert name in contract.HUMAN_STANDALONE_ENTRYPOINTS
            continue
        old_line = (
            contract.local_line(ext) if contract.is_local_ref(ref, consumer)
            else contract.canonical_line(ext)
        )
        text = script.read_text(encoding="utf-8")
        lines = text.splitlines(keepends=True)
        assert sum(line.lstrip().startswith(old_line) for line in lines) == 1
        script.write_text("".join(
            line.replace(old_line, contract.canonical_line(ext), 1)
            if line.lstrip().startswith(old_line) else line
            for line in lines
        ), encoding="utf-8")
        assert contract.is_canonical_ref(
            contract.find_engine_ref(script, ext), consumer, repo_root=root,
        )
    script = entrypoint
    script.with_suffix(".human-output.json").write_text(
        contract.human_output_json(script), encoding="utf-8",
    )
    assert layout in {"canonical", "materialized"}
    if layout == "materialized":
        log = materialize_installer_engine.materialize_ref_into(
            source_consumer_dir=consumer, dest_consumer_dir=consumer,
            canonical_root=root, dest_root=root,
        )
        assert not any(line.startswith("SKIP") for line in log), log
        if name in contract.ADOPTERS:
            assert any(line.startswith("OK") for line in log), log
    return consumer


@pytest.mark.parametrize("layout", ["canonical", "materialized"])
def test_materialized_human_declaration_binds_rewritten_entrypoint(
    tmp_path: Path, layout: str,
) -> None:
    import materialize_installer_engine

    contract = sync_installer_engine.ier
    source_root = tmp_path / "source"
    _copy_real_installer_engine(source_root)
    source = _real_human_consumer(source_root, "agent-bridge", layout)
    destination = tmp_path / "payload"
    shutil.copytree(source, destination)
    scripts = destination / "scripts"
    before = (scripts / "install.ps1").read_bytes()
    log = materialize_installer_engine.materialize_ref_into(
        source_consumer_dir=source, dest_consumer_dir=destination,
        canonical_root=source_root, dest_root=tmp_path,
    )
    if layout == "canonical":
        assert any(line.startswith("OK") for line in log), log
        assert (scripts / "install.ps1").read_bytes() != before
    else:
        assert log == []
        assert (scripts / "install.ps1").read_bytes() == before
    for ext in ("ps1", "sh"):
        emitted = (scripts / f"install.{ext}").read_bytes()
        if ext == "sh":
            assert b"\r\n" not in emitted
        else:
            assert b"\n" not in emitted.replace(b"\r\n", b"")
        assert contract.is_local_ref(
            contract.find_engine_ref(scripts / f"install.{ext}", ext), destination,
        )
    canonical = source_root / "libs" / "installer-engine"
    for asset in (*contract.FILES, *contract.support_files(canonical)):
        assert (scripts / asset).read_bytes() == (canonical / asset).read_bytes()
    assert _human_admission()(scripts / "install.ps1")
    declaration = scripts / "install.human-output.json"
    expected = declaration.read_bytes()
    assert b"\r\n" not in expected
    declaration.write_bytes(expected.replace(b"\n", b"\r\n"))
    materialize_installer_engine.materialize_ref_into(
        source_consumer_dir=source, dest_consumer_dir=destination,
        canonical_root=source_root, dest_root=tmp_path,
    )
    assert declaration.read_bytes() == expected
    snapshot = {path.name: path.read_bytes() for path in scripts.iterdir()}
    assert materialize_installer_engine.materialize_ref_into(
        source_consumer_dir=destination, dest_consumer_dir=destination,
        canonical_root=source_root, dest_root=tmp_path,
    ) == []
    assert {path.name: path.read_bytes() for path in scripts.iterdir()} == snapshot
    with (scripts / contract.HUMAN_HELPER).open("a", encoding="ascii") as stream:
        stream.write("# drift\n")
    assert not _human_admission()(scripts / "install.ps1")
    with pytest.raises(ValueError, match="conflicting native human-output assets"):
        materialize_installer_engine.materialize_ref_into(
            source_consumer_dir=source, dest_consumer_dir=destination,
            canonical_root=source_root, dest_root=tmp_path,
        )


@pytest.mark.parametrize("in_place", [False, True])
@pytest.mark.parametrize("layout", ["canonical", "materialized"])
def test_whole_payload_human_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_place: bool, layout: str,
) -> None:
    import materialize_main

    contract = sync_installer_engine.ier
    names = contract.human_output_adopters(REPO, contract.ADOPTERS)
    monkeypatch.chdir(tmp_path)
    source_root = Path("source")
    destination = Path("payload")
    _copy_real_installer_engine(source_root)
    for name in contract.PYTHON_FILES:
        shutil.copyfile(
            REPO / "libs" / "installer-engine" / name,
            source_root / "libs" / "installer-engine" / name,
        )
    manager = source_root / "worktree-manager"
    manager.mkdir()
    (manager / "pyproject.toml").write_text(
        '[project]\nname = "worktree-manager"\nversion = "0.0.0"\n', encoding="utf-8",
    )
    for name in names:
        source = REPO / "plugins" / name
        consumer = _real_human_consumer(source_root, name, layout)
        (consumer / "pyproject.toml").write_text(
            f'[project]\nname = "{name}"\nversion = "0.0.0"\n', encoding="utf-8",
        )
        for manifest in ("launch-wrapper-assets.json", "packaged-assets.json"):
            if (source / manifest).is_file():
                shutil.copyfile(source / manifest, consumer / manifest)
                data = json.loads((source / manifest).read_text(encoding="utf-8"))
                for group in data.get("groups", [data]):
                    for asset in group["files"]:
                        origin = REPO / group["canonicalDir"] / asset
                        assert origin.resolve().is_relative_to(REPO.resolve())
                        target = source_root / group["canonicalDir"] / asset
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(origin, target)
    original = materialize_main.materialize_launch_wrapper_assets

    def later_owner(dest: Path, *, canonical_root: Path) -> list[str]:
        result = original(dest, canonical_root=canonical_root)
        # Exercise ordering after the real final asset materializer, including
        # the engine's own installer (which has no installer-engine reference).
        script = dest / "plugins" / "agent-worktrees" / "scripts" / "install.ps1"
        with script.open("a", encoding="ascii") as stream:
            stream.write("\n# later owning materializer\n")
        return result

    monkeypatch.setattr(materialize_main, "materialize_launch_wrapper_assets", later_owner)
    if in_place:
        shutil.copytree(source_root, destination)
        report = materialize_main.materialize(destination, canonical_root=destination)
    else:
        report = materialize_main.build(destination, source_root=source_root)
    assert not [line for line in report if line.startswith("SKIP")], report
    supports = _human_admission()
    assert len(names) == 13
    for name in names:
        script = contract.human_output_entrypoint(destination / "plugins" / name)
        assert supports(script), name
        assert (script.parent / contract.HUMAN_HELPER).read_bytes() == (
            REPO / "libs" / "installer-engine" / contract.HUMAN_HELPER
        ).read_bytes()


@pytest.mark.parametrize("plugin", ["agent-bridge", "agent-mcp"])
@pytest.mark.parametrize("initial", ["stale", "absent"])
def test_promotion_refreshes_declared_human_helper_preimages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plugin: str, initial: str,
) -> None:
    import materialize_installer_engine

    contract = sync_installer_engine.ier
    root = tmp_path / "source"
    _copy_real_installer_engine(root)
    for name in contract.PYTHON_FILES:
        shutil.copyfile(
            REPO / "libs" / "installer-engine" / name,
            root / "libs" / "installer-engine" / name,
        )
    interpreter = Path("libs/agent-procutil/src/agent_procutil/_interpreter.py")
    (root / interpreter).parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(REPO / interpreter, root / interpreter)
    consumer = _real_human_consumer(root, plugin, "canonical")
    script = contract.human_output_entrypoint(consumer)
    helper = script.parent / contract.HUMAN_HELPER
    if initial == "stale":
        helper.write_bytes(b"# admitted older human-output initializer\n")
        script.with_suffix(".human-output.json").write_text(
            contract.human_output_json(script), encoding="utf-8",
        )
    else:
        helper.unlink()
    monkeypatch.setattr(sync_installer_engine, "REPO", root)
    monkeypatch.setattr(sync_installer_engine, "CANONICAL_DIR", root / "libs" / "installer-engine")
    monkeypatch.setattr(sync_installer_engine, "ADOPTERS", (plugin,) if plugin == "agent-bridge" else ())
    monkeypatch.setattr(contract, "ADOPTERS", sync_installer_engine.ADOPTERS)
    monkeypatch.setattr(sync_installer_engine, "PYTHON_ADOPTERS", ())
    assert sync_installer_engine.verify(phase="development") == []
    assert sync_installer_engine.verify(phase="materialized")
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    candidate = tmp_path / "candidate"
    shutil.copytree(root, candidate)
    human_sources = materialize_installer_engine.validate_human_output_sources(root)
    log = materialize_installer_engine.materialize_refs(
        candidate, canonical_root=root, human_sources=human_sources,
    )
    log.extend(materialize_installer_engine.materialize_human_output_declarations(
        candidate, canonical_root=root, human_sources=human_sources,
    ))
    assert not any(line.startswith("SKIP") for line in log), log
    emitted = contract.human_output_entrypoint(candidate / "plugins" / plugin)
    assert (emitted.parent / contract.HUMAN_HELPER).read_bytes() == (
        root / "libs" / "installer-engine" / contract.HUMAN_HELPER
    ).read_bytes()
    assert _human_admission()(emitted)
    assert {path: path.read_bytes() for path in root.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize(
    ("plugin", "entrypoint"),
    [("agent-bridge", "install.ps1"), ("agent-containers", "init.ps1"),
     ("agent-mcp", "init.ps1"), ("agent-machines", "init.ps1"),
     ("budget-guidance", "install.ps1")],
)
@pytest.mark.parametrize("asset", ["entrypoint", "declaration", "initializer"])
def test_same_root_invalid_human_source_fails_before_any_rewrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plugin: str, entrypoint: str, asset: str,
) -> None:
    import materialize_main

    root = tmp_path / "source"
    source = REPO / "plugins" / plugin / "scripts"
    scripts = root / "plugins" / plugin / "scripts"
    scripts.mkdir(parents=True)
    assets = {
        "entrypoint": entrypoint,
        "declaration": Path(entrypoint).with_suffix(".human-output.json").name,
        "initializer": "installer-human-output.ps1",
    }
    for name in (assets["entrypoint"], assets["initializer"]):
        shutil.copyfile(source / name, scripts / name)
    (scripts / assets["declaration"]).write_text(
        sync_installer_engine.ier.human_output_json(scripts / entrypoint), encoding="utf-8",
    )
    canonical = root / "libs" / "installer-engine"
    canonical.mkdir(parents=True)
    shutil.copyfile(source / "installer-human-output.ps1", canonical / "installer-human-output.ps1")
    with (scripts / assets[asset]).open("a", encoding="ascii") as stream:
        stream.write("\n# invalid original source\n")
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    monkeypatch.setattr(
        materialize_main, "materialize_file_pointers",
        lambda *args, **kwargs: pytest.fail("rewrites must not precede source validation"),
    )
    with pytest.raises(ValueError, match="conflicting native human-output assets"):
        materialize_main.materialize(root, canonical_root=root)
    assert {path: path.read_bytes() for path in root.rglob("*") if path.is_file()} == before


@pytest.fixture
def fake_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    canonical_dir = tmp_path / "libs" / "installer-engine"
    canonical_dir.mkdir(parents=True)
    (canonical_dir / "installer-engine.ps1").write_text("canonical ps1\n", encoding="utf-8")
    (canonical_dir / "installer-engine.sh").write_text("canonical sh\n", encoding="utf-8")
    (canonical_dir / "installer_engine_process.py").write_text("canonical process\n", encoding="utf-8")
    monkeypatch.setattr(sync_installer_engine, "REPO", tmp_path)
    monkeypatch.setattr(sync_installer_engine, "CANONICAL_DIR", canonical_dir)
    monkeypatch.setattr(sync_installer_engine, "ADOPTERS", ("agent-registered",))
    monkeypatch.setattr(sync_installer_engine, "PYTHON_ADOPTERS", ())
    return tmp_path


def _mk_plugin_scripts(repo: Path, name: str) -> Path:
    scripts = repo / "plugins" / name / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    return scripts


def test_evaluator_bootstrap_delivery_is_scoped_and_byte_identical(fake_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync_installer_engine, "ADOPTERS", ())
    monkeypatch.setattr(sync_installer_engine.ier, "STANDALONE_NATIVE_ADOPTERS", ())
    monkeypatch.setattr(sync_installer_engine.ier, "NATIVE_SUPPORT_FILES", {})
    source = sync_installer_engine.CANONICAL_DIR / sync_installer_engine.BOOTSTRAP_FILE
    source.write_bytes(b"function Resolve-EvaluatorBootstrapPython {}\n")
    for plugin in (*sync_installer_engine.BOOTSTRAP_ADOPTERS, "agent-unrelated"):
        _mk_plugin_scripts(fake_repo, plugin)
    assert len(sync_installer_engine.verify()) == 2
    written = sync_installer_engine.sync()
    assert set(written) == {
        f"plugins/{name}/scripts/bootstrap-python.ps1"
        for name in sync_installer_engine.BOOTSTRAP_ADOPTERS
    }
    assert sync_installer_engine.verify() == []
    assert not (fake_repo / "plugins/agent-unrelated/scripts/bootstrap-python.ps1").exists()
    target = fake_repo / "plugins/agent-codespaces/scripts/bootstrap-python.ps1"
    target.write_bytes(b"drift\n")
    assert any("evaluator bootstrap" in problem for problem in sync_installer_engine.verify())
    assert sync_installer_engine.sync() == ["plugins/agent-codespaces/scripts/bootstrap-python.ps1"]
    assert target.read_bytes() == source.read_bytes()
    source.unlink()
    assert any("evaluator bootstrap" in problem for problem in sync_installer_engine.verify())
    with pytest.raises(FileNotFoundError, match="canonical evaluator bootstrap"):
        sync_installer_engine.sync()


def test_evaluator_bootstrap_refuses_linked_delivery(fake_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync_installer_engine, "ADOPTERS", ())
    monkeypatch.setattr(sync_installer_engine.ier, "NATIVE_SUPPORT_FILES", {})
    source = sync_installer_engine.CANONICAL_DIR / sync_installer_engine.BOOTSTRAP_FILE
    source.write_bytes(b"canonical\n")
    scripts = _mk_plugin_scripts(fake_repo, "agent-codespaces")
    foreign = fake_repo / "foreign.ps1"
    foreign.write_bytes(b"preserve\n")
    try:
        (scripts / sync_installer_engine.BOOTSTRAP_FILE).symlink_to(foreign)
    except OSError as error:
        if getattr(error, "winerror", None) == 1314:
            pytest.skip("Windows symlink permission is unavailable")
        raise
    assert any("symlink" in problem for problem in sync_installer_engine.verify())
    with pytest.raises(RuntimeError, match="linked evaluator bootstrap"):
        sync_installer_engine.sync()
    assert foreign.read_bytes() == b"preserve\n"


def test_python_engine_ships_and_checks_all_owned_process_files(fake_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync_installer_engine, "ADOPTERS", ())
    monkeypatch.setattr(sync_installer_engine, "PYTHON_ADOPTERS", ("agent-python",))
    files = (*sync_installer_engine.ier.PYTHON_FILES, *sync_installer_engine.ier.SUPPORT_FILES)
    for name in files:
        (sync_installer_engine.CANONICAL_DIR / name).write_text(name, encoding="utf-8")
    assert len(sync_installer_engine.verify()) == len(files)
    assert len(sync_installer_engine.sync()) == len(files)
    assert sync_installer_engine.verify() == []
    scripts = fake_repo / "plugins" / "agent-python" / "scripts"
    (scripts / "installer_engine_process.py").write_text("drift", encoding="utf-8")
    assert any("installer_engine_process.py" in problem for problem in sync_installer_engine.verify())
    assert len(sync_installer_engine.sync()) == 1
    assert sync_installer_engine.verify() == []


@pytest.mark.parametrize("plugin", ["agent-pull-requests", "agent-ssh", "agent-codespaces", "agent-bridge"])
def test_first_use_input_freezer_uses_canonical_projection_owner(plugin: str, tmp_path: Path) -> None:
    contract = sync_installer_engine.ier
    consumer = REPO / "plugins" / plugin
    assert consumer in contract.python_adopter_dirs(REPO)
    names = (*contract.PYTHON_FILES, *contract.SUPPORT_FILES)
    candidate = _materialized_consumer(consumer, tmp_path, names)
    for name in names:
        assert (candidate / "scripts" / name).read_bytes() == (
            REPO / "libs" / "installer-engine" / name
        ).read_bytes()


def test_unregistered_python_engine_is_rejected(fake_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync_installer_engine, "ADOPTERS", ())
    scripts = _mk_plugin_scripts(fake_repo, "agent-unregistered")
    (scripts / "installer_engine.py").write_text("stray", encoding="utf-8")
    assert any("unregistered Python" in problem for problem in sync_installer_engine.verify())


def test_standalone_native_engine_uses_existing_sync_owner(fake_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    contract = sync_installer_engine.ier
    monkeypatch.setattr(sync_installer_engine, "ADOPTERS", ())
    monkeypatch.setattr(contract, "STANDALONE_PYTHON_ADOPTERS", ())
    consumer = fake_repo / "libs" / "update-driver"
    consumer.mkdir()
    native_files = contract.native_files(consumer, fake_repo)
    for name in native_files:
        if name in contract.FILES:
            continue
        contract.native_source(sync_installer_engine.CANONICAL_DIR, name).write_text(
            "canonical native support\n", encoding="utf-8",
        )
    assert len(sync_installer_engine.verify()) == len(native_files)
    assert len(sync_installer_engine.sync()) == len(native_files)
    assert sync_installer_engine.verify() == []
    for name in native_files:
        assert (consumer / "scripts" / name).read_bytes() == (
            contract.native_source(sync_installer_engine.CANONICAL_DIR, name)
        ).read_bytes()
    (consumer / "scripts" / "installer_dependency_config.py").write_text("drift", encoding="utf-8")
    assert len(sync_installer_engine.verify()) == 1
    assert len(sync_installer_engine.sync()) == 1
    assert sync_installer_engine.verify() == []


def test_standalone_native_engine_refuses_linked_destination(
    fake_repo: Path, monkeypatch: pytest.MonkeyPatch, native_file_symlink: Callable[[Path, Path], None],
) -> None:
    contract = sync_installer_engine.ier
    monkeypatch.setattr(sync_installer_engine, "ADOPTERS", ())
    monkeypatch.setattr(contract, "STANDALONE_PYTHON_ADOPTERS", ())
    scripts = fake_repo / "libs" / "update-driver" / "scripts"
    scripts.mkdir(parents=True)
    target = fake_repo / "untouched"
    target.write_text("not a generated helper", encoding="utf-8")
    native_file_symlink(scripts / "installer-engine.ps1", target)
    assert any("symlink" in problem for problem in sync_installer_engine.verify())
    with pytest.raises(RuntimeError, match="symlink"):
        sync_installer_engine.sync()
    assert target.read_text(encoding="utf-8") == "not a generated helper"


def _write_canonical_refs(scripts: Path) -> None:
    (scripts / "install.ps1").write_text(
        ". (Join-Path $PSScriptRoot '..\\..\\..\\libs\\installer-engine\\installer-engine.ps1')\n",
        encoding="utf-8",
    )
    (scripts / "install.sh").write_text(
        '. "$SCRIPT_DIR/../../../libs/installer-engine/installer-engine.sh"\n',
        encoding="utf-8",
    )


def _write_local_refs(scripts: Path) -> None:
    (scripts / "install.ps1").write_text(
        ". (Join-Path $PSScriptRoot 'installer-engine.ps1')\n",
        encoding="utf-8",
    )
    (scripts / "install.sh").write_text(
        '. "$SCRIPT_DIR/installer-engine.sh"\n',
        encoding="utf-8",
    )


def test_verify_passes_when_adopter_is_byte_identical(fake_repo: Path) -> None:
    scripts = _mk_plugin_scripts(fake_repo, "agent-registered")
    _write_local_refs(scripts)
    (scripts / "installer-engine.ps1").write_text("canonical ps1\n", encoding="utf-8")
    (scripts / "installer-engine.sh").write_text("canonical sh\n", encoding="utf-8")

    assert sync_installer_engine.verify() == []


def test_verify_accepts_a_canonical_reference_with_no_local_copy(fake_repo: Path) -> None:
    scripts = _mk_plugin_scripts(fake_repo, "agent-registered")
    _write_canonical_refs(scripts)

    assert sync_installer_engine.verify() == []


def test_verify_flags_drifted_registered_adopter(fake_repo: Path) -> None:
    scripts = _mk_plugin_scripts(fake_repo, "agent-registered")
    _write_local_refs(scripts)
    (scripts / "installer-engine.ps1").write_text("drifted content\n", encoding="utf-8")
    (scripts / "installer-engine.sh").write_text("canonical sh\n", encoding="utf-8")

    problems = sync_installer_engine.verify()

    assert any("differs from" in p and "installer-engine.ps1" in p for p in problems)


def test_verify_flags_missing_registered_adopter(fake_repo: Path) -> None:
    # agent-registered is declared in ADOPTERS but never vendored the files.
    assert any("is missing" in p for p in sync_installer_engine.verify())


def test_verify_flags_unregistered_adopter_with_a_stray_copy(fake_repo: Path) -> None:
    # The registered adopter is in sync...
    scripts = _mk_plugin_scripts(fake_repo, "agent-registered")
    _write_local_refs(scripts)
    (scripts / "installer-engine.ps1").write_text("canonical ps1\n", encoding="utf-8")
    (scripts / "installer-engine.sh").write_text("canonical sh\n", encoding="utf-8")
    # ...but a second plugin has its own copy without being added to ADOPTERS.
    stray_scripts = _mk_plugin_scripts(fake_repo, "agent-unregistered")
    (stray_scripts / "installer-engine.ps1").write_text("canonical ps1\n", encoding="utf-8")

    problems = sync_installer_engine.verify()

    assert any(
        "agent-unregistered" in p and "not listed in ADOPTERS" in p for p in problems
    )


def test_verify_flags_unregistered_adopter_with_local_ref_and_no_copy(fake_repo: Path) -> None:
    scripts = _mk_plugin_scripts(fake_repo, "agent-registered")
    _write_local_refs(scripts)
    (scripts / "installer-engine.ps1").write_text("canonical ps1\n", encoding="utf-8")
    (scripts / "installer-engine.sh").write_text("canonical sh\n", encoding="utf-8")

    stray_scripts = _mk_plugin_scripts(fake_repo, "agent-unregistered")
    _write_local_refs(stray_scripts)

    problems = sync_installer_engine.verify()

    assert any(
        "agent-unregistered" in p and "not listed in ADOPTERS" in p for p in problems
    )


def test_verify_flags_unregistered_adopter_with_trailing_comment_ref_and_no_copy(fake_repo: Path) -> None:
    scripts = _mk_plugin_scripts(fake_repo, "agent-registered")
    _write_local_refs(scripts)
    (scripts / "installer-engine.ps1").write_text("canonical ps1\n", encoding="utf-8")
    (scripts / "installer-engine.sh").write_text("canonical sh\n", encoding="utf-8")

    stray_scripts = _mk_plugin_scripts(fake_repo, "agent-unregistered")
    (stray_scripts / "install.sh").write_text(
        '. "$SCRIPT_DIR/installer-engine.sh" # load helpers\n',
        encoding="utf-8",
    )
    (stray_scripts / "install.ps1").write_text(
        ". (Join-Path $PSScriptRoot 'installer-engine.ps1') # load helpers\n",
        encoding="utf-8",
    )

    problems = sync_installer_engine.verify()

    assert any(
        "agent-unregistered" in p and "not listed in ADOPTERS" in p for p in problems
    )


def test_verify_ignores_plugin_with_no_installer_engine_file(fake_repo: Path) -> None:
    scripts = _mk_plugin_scripts(fake_repo, "agent-registered")
    _write_local_refs(scripts)
    (scripts / "installer-engine.ps1").write_text("canonical ps1\n", encoding="utf-8")
    (scripts / "installer-engine.sh").write_text("canonical sh\n", encoding="utf-8")
    _mk_plugin_scripts(fake_repo, "agent-unrelated")

    assert sync_installer_engine.verify() == []


def test_verify_flags_an_escaping_noncanonical_reference(fake_repo: Path) -> None:
    scripts = _mk_plugin_scripts(fake_repo, "agent-registered")
    (scripts / "install.sh").write_text(
        '. "$SCRIPT_DIR/../../../outside/installer-engine.sh"\n',
        encoding="utf-8",
    )
    (scripts / "install.ps1").write_text(
        ". (Join-Path $PSScriptRoot '..\\..\\..\\libs\\installer-engine\\installer-engine.ps1')\n",
        encoding="utf-8",
    )
    outside = fake_repo / "outside"
    outside.mkdir()
    (outside / "installer-engine.sh").write_text("nope\n", encoding="utf-8")

    problems = sync_installer_engine.verify()

    assert any("which is not libs/installer-engine/installer-engine.sh" in p for p in problems)


def test_verify_rejects_malformed_local_reference_even_when_copies_exist(fake_repo: Path) -> None:
    scripts = _mk_plugin_scripts(fake_repo, "agent-registered")
    (scripts / "install.ps1").write_text(
        ". (Join-Path $PSScriptRoot 'missing/installer-engine.ps1')\n",
        encoding="utf-8",
    )
    (scripts / "install.sh").write_text(
        '. "$SCRIPT_DIR/missing/installer-engine.sh"\n',
        encoding="utf-8",
    )
    (scripts / "installer-engine.ps1").write_text("canonical ps1\n", encoding="utf-8")
    (scripts / "installer-engine.sh").write_text("canonical sh\n", encoding="utf-8")

    problems = sync_installer_engine.verify()

    assert any("neither" in p and "installer-engine.sh" in p for p in problems)
    assert any("neither" in p and "installer-engine.ps1" in p for p in problems)


def test_verify_rejects_normalized_local_reference_with_missing_intermediate(fake_repo: Path) -> None:
    scripts = _mk_plugin_scripts(fake_repo, "agent-registered")
    (scripts / "install.sh").write_text(
        '. "$SCRIPT_DIR/missing/../installer-engine.sh"\n',
        encoding="utf-8",
    )
    (scripts / "install.ps1").write_text(
        ". (Join-Path $PSScriptRoot 'missing\\..\\installer-engine.ps1')\n",
        encoding="utf-8",
    )
    (scripts / "installer-engine.ps1").write_text("canonical ps1\n", encoding="utf-8")
    (scripts / "installer-engine.sh").write_text("canonical sh\n", encoding="utf-8")

    problems = sync_installer_engine.verify()

    assert any("neither" in p and "missing/../installer-engine.sh" in p for p in problems)
    assert any("neither" in p and "missing\\..\\installer-engine.ps1" in p for p in problems)


def test_verify_rejects_mismatched_powershell_quotes(fake_repo: Path) -> None:
    scripts = _mk_plugin_scripts(fake_repo, "agent-registered")
    (scripts / "install.ps1").write_text(
        ". (Join-Path $PSScriptRoot '..\\..\\..\\libs\\installer-engine\\installer-engine.ps1\")\n",
        encoding="utf-8",
    )
    (scripts / "install.sh").write_text(
        '. "$SCRIPT_DIR/../../../libs/installer-engine/installer-engine.sh"\n',
        encoding="utf-8",
    )

    problems = sync_installer_engine.verify()

    assert any("does not source installer-engine" in p for p in problems)


def test_verify_rejects_mixed_local_and_canonical_forms(fake_repo: Path) -> None:
    scripts = _mk_plugin_scripts(fake_repo, "agent-registered")
    (scripts / "install.ps1").write_text(
        ". (Join-Path $PSScriptRoot 'installer-engine.ps1')\n",
        encoding="utf-8",
    )
    (scripts / "install.sh").write_text(
        '. "$SCRIPT_DIR/../../../libs/installer-engine/installer-engine.sh"\n',
        encoding="utf-8",
    )
    (scripts / "installer-engine.ps1").write_text("canonical ps1\n", encoding="utf-8")

    problems = sync_installer_engine.verify()

    assert any("mixes installer-engine forms" in p for p in problems)


def test_verify_rejects_symlinked_canonical_engine(fake_repo: Path, native_file_symlink: Callable[[Path, Path], None]) -> None:
    scripts = _mk_plugin_scripts(fake_repo, "agent-registered")
    _write_canonical_refs(scripts)
    real = fake_repo / "outside"
    real.mkdir()
    (real / "installer-engine.ps1").write_text("canonical ps1\n", encoding="utf-8")
    (real / "installer-engine.sh").write_text("canonical sh\n", encoding="utf-8")
    for name in ("installer-engine.ps1", "installer-engine.sh"):
        (fake_repo / "libs" / "installer-engine" / name).unlink()
        native_file_symlink(fake_repo / "libs" / "installer-engine" / name, real / name)

    problems = sync_installer_engine.verify()

    assert any("is a symlink -- refusing" in p for p in problems)


def test_verify_rejects_symlinked_canonical_engine_in_local_mode(fake_repo: Path, native_file_symlink: Callable[[Path, Path], None]) -> None:
    scripts = _mk_plugin_scripts(fake_repo, "agent-registered")
    _write_local_refs(scripts)
    (scripts / "installer-engine.ps1").write_text("canonical ps1\n", encoding="utf-8")
    (scripts / "installer-engine.sh").write_text("canonical sh\n", encoding="utf-8")
    real = fake_repo / "outside"
    real.mkdir()
    (real / "installer-engine.ps1").write_text("canonical ps1\n", encoding="utf-8")
    (real / "installer-engine.sh").write_text("canonical sh\n", encoding="utf-8")
    for name in ("installer-engine.ps1", "installer-engine.sh"):
        (fake_repo / "libs" / "installer-engine" / name).unlink()
        native_file_symlink(fake_repo / "libs" / "installer-engine" / name, real / name)

    problems = sync_installer_engine.verify()

    assert any("is a symlink -- refusing" in p for p in problems)


def test_verify_flags_duplicate_engine_source_lines(fake_repo: Path) -> None:
    scripts = _mk_plugin_scripts(fake_repo, "agent-registered")
    (scripts / "install.sh").write_text(
        '. "$SCRIPT_DIR/../../../libs/installer-engine/installer-engine.sh"\n'
        '. "$SCRIPT_DIR/../../../libs/installer-engine/installer-engine.sh"\n',
        encoding="utf-8",
    )
    (scripts / "install.ps1").write_text(
        ". (Join-Path $PSScriptRoot '..\\..\\..\\libs\\installer-engine\\installer-engine.ps1')\n",
        encoding="utf-8",
    )

    problems = sync_installer_engine.verify()

    assert any("contains 2 installer-engine source lines" in p for p in problems)


def test_sync_repairs_missing_local_copy_when_wrappers_are_local(fake_repo: Path) -> None:
    scripts = _mk_plugin_scripts(fake_repo, "agent-registered")
    _write_local_refs(scripts)

    written = sync_installer_engine.sync()

    assert "plugins/agent-registered/scripts/installer-engine.ps1" in written
    assert "plugins/agent-registered/scripts/installer-engine.sh" in written
    assert (scripts / "installer-engine.ps1").read_text(encoding="utf-8") == "canonical ps1\n"
    assert (scripts / "installer-engine.sh").read_text(encoding="utf-8") == "canonical sh\n"


def test_sync_removes_stale_local_copy_when_wrappers_are_canonical(fake_repo: Path) -> None:
    scripts = _mk_plugin_scripts(fake_repo, "agent-registered")
    _write_canonical_refs(scripts)
    (scripts / "installer-engine.ps1").write_text("stale\n", encoding="utf-8")
    (scripts / "installer-engine.sh").write_text("stale\n", encoding="utf-8")

    written = sync_installer_engine.sync()

    assert "removed plugins/agent-registered/scripts/installer-engine.ps1" in written
    assert "removed plugins/agent-registered/scripts/installer-engine.sh" in written
    assert not (scripts / "installer-engine.ps1").exists()
    assert not (scripts / "installer-engine.sh").exists()


@pytest.mark.parametrize("mode", ["canonical", "local"])
@pytest.mark.parametrize("initial", ["missing", "stale"])
def test_sync_repairs_python_support_in_both_wrapper_modes(fake_repo: Path, mode: str, initial: str) -> None:
    scripts = _mk_plugin_scripts(fake_repo, "agent-registered")
    writer = _write_canonical_refs if mode == "canonical" else _write_local_refs
    writer(scripts)
    canonical = fake_repo / "libs" / "installer-engine"
    with (canonical / "installer-engine.sh").open("a", encoding="utf-8") as stream:
        stream.write("# installer_dependency_policy.py\n")
    for name in sync_installer_engine.ier.SUPPORT_FILES:
        source = canonical / name
        source.write_text(f"# canonical {name}\n", encoding="utf-8")
        source.chmod(0o700)
        if initial == "stale":
            (scripts / name).write_text("# stale support\n", encoding="utf-8")
    if mode == "canonical" and initial == "missing":
        assert sync_installer_engine.verify() == []
    else:
        assert sync_installer_engine.verify()
    written = sync_installer_engine.sync()
    for name in sync_installer_engine.ier.SUPPORT_FILES:
        source = canonical / name
        destination = scripts / name
        assert f"plugins/agent-registered/scripts/{name}" in written
        assert destination.read_bytes() == source.read_bytes()
        if os.name != "nt":
            assert stat.S_IMODE(destination.stat().st_mode) == stat.S_IMODE(source.stat().st_mode)
    for name in sync_installer_engine.FILES:
        assert (scripts / name).exists() == (mode == "local")
    assert sync_installer_engine.verify() == []
    assert sync_installer_engine.sync() == []


def _promotion_installer_source(
    root: Path, *, stale: bool, consumer_names: set[str] | None = None,
) -> set[Path]:
    contract = sync_installer_engine.ier
    _copy_real_installer_engine(root)
    canonical = root / "libs" / "installer-engine"
    for name in contract.PYTHON_FILES:
        (canonical / name).write_bytes((REPO / "libs" / "installer-engine" / name).read_bytes())
    # Native aliases can create another registered adopter's source directory.
    for plugin in contract.ADOPTERS:
        scripts = root / "plugins" / plugin / "scripts"
        if scripts.is_dir():
            _write_canonical_refs(scripts)
    consumers = {root / "plugins" / name for name in (*contract.ADOPTERS, *contract.PYTHON_ADOPTERS)}
    consumers.update(root / name for name in (
        *contract.STANDALONE_PYTHON_ADOPTERS, *contract.STANDALONE_NATIVE_ADOPTERS,
    ))
    if consumer_names is not None:
        consumers = {consumer for consumer in consumers if consumer.name in consumer_names}
    for consumer in consumers:
        scripts = consumer / "scripts"
        scripts.mkdir(parents=True, exist_ok=True)
        if consumer.parent.name == "plugins" and consumer.name in contract.ADOPTERS:
            _write_canonical_refs(scripts)
        if stale:
            (scripts / "installer_engine_commands.py").write_bytes(b"# reviewed old derived helper\n")
    (root / "unrelated.txt").write_bytes(b"retain")
    foreign = root / "plugins" / "foreign" / "scripts"
    foreign.mkdir(parents=True)
    (foreign / "installer_engine_commands.py").write_bytes(b"# foreign command owner\n")
    return consumers


@pytest.mark.parametrize("stale", [False, True], ids=["absent", "stale"])
def test_promotion_materializes_all_declared_installer_consumers_without_source_writes(tmp_path: Path, stale: bool) -> None:
    import materialize_installer_engine as materializer

    source, candidate = tmp_path / "source", tmp_path / "candidate"
    consumers = _promotion_installer_source(source, stale=stale)
    before = {path.relative_to(source): path.read_bytes() for path in source.rglob("*") if path.is_file()}
    shutil.copytree(source, candidate)
    log = materializer.materialize_refs(candidate, canonical_root=source)
    assert not any(line.startswith("SKIP") for line in log), log
    assert len(consumers) == 15
    for consumer in consumers:
        actual = candidate / consumer.relative_to(source) / "scripts" / "installer_engine_commands.py"
        assert actual.read_bytes() == before[Path("libs/installer-engine/installer_engine_commands.py")]
    for plugin in sync_installer_engine.ier.ADOPTERS:
        for ext in ("ps1", "sh"):
            consumer = candidate / "plugins" / plugin
            ref = sync_installer_engine.ier.find_engine_ref(consumer / "scripts" / f"install.{ext}", ext)
            assert sync_installer_engine.ier.is_local_ref(ref, consumer)
    assert (candidate / "unrelated.txt").read_bytes() == b"retain"
    assert (candidate / "plugins/foreign/scripts/installer_engine_commands.py").read_bytes() == b"# foreign command owner\n"
    assert before == {path.relative_to(source): path.read_bytes() for path in source.rglob("*") if path.is_file()}


def test_hosted_candidate_verifier_uses_candidate_canonical_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ast
    import yaml

    source, candidate = tmp_path / "source", tmp_path / "candidate"
    canonical = source / "libs/installer-engine"
    canonical.mkdir(parents=True)
    for name in ("installer-engine.ps1", "installer-engine.sh", "installer_engine_process.py"):
        (canonical / name).write_bytes(b"# fixture\n")
    helper_name = "installer_engine_commands.py"
    (canonical / helper_name).write_bytes(b"# canonical helper\n")
    scripts = _mk_plugin_scripts(source, "agent-python")
    shutil.copyfile(canonical / helper_name, scripts / helper_name)
    monkeypatch.setattr(sync_installer_engine, "ADOPTERS", ())
    monkeypatch.setattr(sync_installer_engine, "PYTHON_ADOPTERS", ("agent-python",))
    monkeypatch.setattr(sync_installer_engine.ier, "PYTHON_FILES", (helper_name,))
    monkeypatch.setattr(sync_installer_engine.ier, "SUPPORT_FILES", ())
    before = {path.relative_to(source): path.read_bytes() for path in source.rglob("*") if path.is_file()}
    shutil.copytree(source, candidate)
    monkeypatch.setattr(sync_installer_engine, "CANONICAL_DIR", source / "libs/installer-engine")
    monkeypatch.setattr(sync_installer_engine, "REPO", source)
    workflow = yaml.safe_load(
        (REPO / ".github/workflows/bootstrap-update-native-acceptance.yml").read_text(),
    )
    program = workflow["jobs"]["promotion-copies"]["steps"][-1]["run"]
    program = program.split("python -B - <<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
    bindings: list[ast.stmt] = [
        node for node in ast.walk(ast.parse(program))
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name)
            and target.value.id == "sync" and target.attr in {"REPO", "CANONICAL_DIR"}
            for target in node.targets
        )
    ]
    exec(compile(ast.Module(body=bindings, type_ignores=[]), "<hosted-candidate-bindings>", "exec"), {
        "sync": sync_installer_engine, "candidate": candidate,
    })
    assert sync_installer_engine.verify() == []
    helper = candidate / "libs/installer-engine" / helper_name
    helper.write_bytes(helper.read_bytes() + b"\n# candidate canonical drift\n")
    assert any("differs from canonical Python engine" in problem
               for problem in sync_installer_engine.verify())
    assert before == {path.relative_to(source): path.read_bytes() for path in source.rglob("*") if path.is_file()}


@pytest.mark.parametrize("change", ["foreign", "directory", "shared-inode"])
def test_promotion_refuses_foreign_or_nonordinary_derived_slots_before_writes(tmp_path: Path, change: str) -> None:
    import materialize_installer_engine as materializer

    source, candidate = tmp_path / "source", tmp_path / "candidate"
    _promotion_installer_source(source, stale=True)
    shutil.copytree(source, candidate)
    target = candidate / "plugins/agent-vault/scripts/installer_engine_commands.py"
    target.unlink()
    if change == "foreign":
        target.write_bytes(b"# unreviewed candidate replacement\n")
    elif change == "directory":
        target.mkdir()
    else:
        os.link(source / "libs/installer-engine/installer_engine_commands.py", target)
    untouched = candidate / "plugins/agent-bridge/scripts/installer_engine_commands.py"
    before = untouched.read_bytes()
    log = materializer.materialize_refs(candidate, canonical_root=source)
    assert any(line.startswith("SKIP") for line in log), log
    assert untouched.read_bytes() == before


@pytest.mark.parametrize("same_root", [True, False], ids=["same-root", "separate-root"])
@pytest.mark.parametrize("stale", [False, True], ids=["absent", "stale"])
def test_promotion_refreshes_locally_referenced_native_writers(tmp_path: Path, same_root: bool, stale: bool) -> None:
    import materialize_installer_engine as materializer

    source = tmp_path / "source"
    _promotion_installer_source(source, stale=False, consumer_names={"agent-vault"})
    scripts = source / "plugins/agent-vault/scripts"
    for ext in ("ps1", "sh"):
        (scripts / f"install.{ext}").write_text(
            sync_installer_engine.ier.local_line(ext) + "\n", encoding="utf-8",
        )
        if stale:
            (scripts / f"installer-engine.{ext}").write_bytes(b"# reviewed previous writer\n")
    before = {path.relative_to(source): path.read_bytes() for path in source.rglob("*") if path.is_file()}
    candidate = source if same_root else tmp_path / "candidate"
    if not same_root:
        shutil.copytree(source, candidate)
    log = materializer.materialize_refs(candidate, canonical_root=source)
    assert not any(line.startswith("SKIP") for line in log), log
    for ext in ("ps1", "sh"):
        relative = Path(f"libs/installer-engine/installer-engine.{ext}")
        assert (candidate / f"plugins/agent-vault/scripts/installer-engine.{ext}").read_bytes() == before[relative]
        assert (source / relative).read_bytes() == before[relative]
        assert sync_installer_engine.ier.is_local_ref(
            sync_installer_engine.ier.find_engine_ref(candidate / f"plugins/agent-vault/scripts/install.{ext}", ext),
            candidate / "plugins/agent-vault",
        )
    if not same_root:
        assert before == {path.relative_to(source): path.read_bytes() for path in source.rglob("*") if path.is_file()}


@pytest.mark.parametrize("initial", ["absent", "dev-copy"])
def test_materialized_vault_copied_recognizer_preserves_foreign_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, initial: str) -> None:
    import materialize_installer_engine as materializer

    source, candidate = tmp_path / "source", tmp_path / "candidate"
    _promotion_installer_source(source, stale=False, consumer_names={"agent-vault"})
    source_payload = source / "plugins/agent-vault"
    scripts = source_payload / "scripts"
    actual_scripts = REPO / "plugins/agent-vault/scripts"
    (source_payload / "plugin.json").write_bytes((actual_scripts.parent / "plugin.json").read_bytes())
    for name in ("install.sh", "install.ps1", "installer-human-output.ps1"):
        (scripts / name).write_bytes((actual_scripts / name).read_bytes())
    if initial == "dev-copy":
        (scripts / "installer_engine_commands.py").write_bytes(
            (actual_scripts / "installer_engine_commands.py").read_bytes(),
        )
    before = {path.relative_to(source): path.read_bytes() for path in source.rglob("*") if path.is_file()}
    payload = candidate / "plugins/agent-vault"
    shutil.copytree(source_payload, payload)
    log = materializer.materialize_refs(candidate, canonical_root=source)
    assert not any(line.startswith("SKIP") for line in log), log
    assert not (candidate / "libs").exists()
    assert (payload / "plugin.json").read_bytes() == before[Path("plugins/agent-vault/plugin.json")]
    canonical = source / "libs/installer-engine"
    commands_path = payload / "scripts/installer_engine_commands.py"
    assert commands_path.read_bytes() == before[Path("libs/installer-engine/installer_engine_commands.py")]
    for name in ("installer_engine_uninstall.py", "installer-engine.sh", "installer-engine.ps1"):
        assert (payload / "scripts" / name).read_bytes() == (canonical / name).read_bytes()

    spec = importlib.util.spec_from_file_location(
        "materialized_vault_uninstall_consumer", payload / "scripts/installer_engine_uninstall.py",
    )
    assert spec is not None and spec.loader is not None
    subject = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, subject)
    spec.loader.exec_module(subject)
    assert subject._local_bindings.__code__.co_filename == str(payload / "scripts/installer_engine_uninstall.py")
    assert subject._dependency(payload, commands_path.name) == commands_path
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    root = home / ".agent-vault"
    profile = subject.profile_for(payload, "agent-vault")
    directory = home / ".local/bin"
    directory.mkdir(parents=True)
    stub = directory / "agent-vault"
    content = f'# old resolve-runtime {root} {profile.module}\nexec operator-tool "$@"\n'
    stub.write_text(content, encoding="utf-8")
    assert subject._local_bindings(payload, root, profile) == (directory, ())
    assert stub.read_text(encoding="utf-8") == content

    loaded = [
        module for name, module in sys.modules.items()
        if name.startswith("_finite_uninstall_") and getattr(module, "__file__", None) == str(commands_path)
    ]
    assert len(loaded) == 1
    commands = loaded[0]
    assert commands.owned_local_names.__code__.co_filename == str(commands_path)
    templates = commands._templates(payload, root, "agent-vault")
    owned_text = templates["agent-vault"][0]
    assert "_scope_requested=0" in owned_text
    stub.write_text(owned_text, encoding="utf-8")
    assert subject._local_bindings(payload, root, profile) == (directory, ("agent-vault",))
    assert stub.read_text(encoding="utf-8") == owned_text
    assert before == {path.relative_to(source): path.read_bytes() for path in source.rglob("*") if path.is_file()}


def test_promotion_refuses_linked_derived_slot(tmp_path: Path, native_file_symlink: Callable[[Path, Path], None]) -> None:
    import materialize_installer_engine as materializer

    source, candidate = tmp_path / "source", tmp_path / "candidate"
    _promotion_installer_source(source, stale=False)
    shutil.copytree(source, candidate)
    outside = tmp_path / "foreign.py"
    outside.write_bytes(b"# retain foreign bytes\n")
    target = candidate / "plugins/agent-vault/scripts/installer_engine_commands.py"
    native_file_symlink(target, outside)
    log = materializer.materialize_refs(candidate, canonical_root=source)
    assert any(line.startswith("SKIP") for line in log), log
    assert outside.read_bytes() == b"# retain foreign bytes\n"


def test_promotion_checks_actual_postwrite_bytes_before_reporting_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import materialize_installer_engine as materializer

    source, candidate = tmp_path / "source", tmp_path / "candidate"
    _promotion_installer_source(source, stale=True, consumer_names={"agent-vault"})
    shutil.copytree(source, candidate)
    target = candidate / "plugins/agent-vault/scripts/installer_engine_commands.py"
    canonical = source / "libs/installer-engine/installer_engine_commands.py"
    expected = canonical.read_bytes()
    original = Path.write_bytes
    written = []

    def corrupt_after_real_write(path: Path, content: bytes) -> int:
        result = original(path, content)
        if path == target:
            written.append(content)
            original(path, b"# changed after the real canonical write\n")
        return result

    monkeypatch.setattr(Path, "write_bytes", corrupt_after_real_write)
    log = materializer.materialize_refs(candidate, canonical_root=source)
    assert written == [expected]
    assert target.read_bytes() != expected
    assert canonical.read_bytes() == expected
    assert any(line.startswith("SKIP") and "postwrite bytes" in line for line in log), log
    assert not any(line.startswith("OK") for line in log), log


@pytest.mark.parametrize("initial", ["absent", "stale", "foreign"])
@pytest.mark.parametrize("reference", ["local", "canonical"])
def test_single_consumer_release_wrapper_refreshes_local_reference_assets(tmp_path: Path, initial: str, reference: str) -> None:
    import materialize_main
    import materialize_installer_engine as materializer

    source = tmp_path / "source"
    _promotion_installer_source(source, stale=initial != "absent", consumer_names={"agent-vault"})
    consumer = source / "plugins/agent-vault"
    if reference == "local":
        _write_local_refs(consumer / "scripts")
    candidate = tmp_path / "preview"
    shutil.copytree(consumer, candidate)
    target = candidate / "scripts/installer_engine_commands.py"
    if initial == "foreign":
        target.write_bytes(b"# foreign replacement\n")
    before = {path.relative_to(source): path.read_bytes() for path in source.rglob("*") if path.is_file()}
    candidate_before = {path.relative_to(candidate): path.read_bytes()
                        for path in candidate.rglob("*") if path.is_file()}
    log = materialize_main.materialize_installer_engine_ref_into(
        source_consumer_dir=consumer, dest_consumer_dir=candidate, canonical_root=source,
    )
    if initial == "foreign":
        assert any(line.startswith("SKIP") and "foreign content" in line for line in log), log
        assert candidate_before == {path.relative_to(candidate): path.read_bytes()
                                    for path in candidate.rglob("*") if path.is_file()}
    else:
        assert log and not any(line.startswith("SKIP") for line in log), log
        for canonical, emitted in materializer.derived_file_pairs(
            source, candidate, copied_consumer=(consumer, candidate),
        ):
            assert emitted.read_bytes() == canonical.read_bytes()
    assert before == {path.relative_to(source): path.read_bytes()
                      for path in source.rglob("*") if path.is_file()}, log


def test_promotion_checks_postwrite_single_link_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import materialize_installer_engine as materializer

    source, candidate = tmp_path / "source", tmp_path / "candidate"
    _promotion_installer_source(source, stale=True, consumer_names={"agent-vault"})
    shutil.copytree(source, candidate)
    target = candidate / "plugins/agent-vault/scripts/installer_engine_commands.py"
    extra_link = candidate / "shared-copy.py"
    original = Path.write_bytes
    written = []

    def share_after_real_write(path: Path, content: bytes) -> int:
        result = original(path, content)
        if path == target:
            written.append(content)
            os.link(path, extra_link)
        return result

    monkeypatch.setattr(Path, "write_bytes", share_after_real_write)
    log = materializer.materialize_refs(candidate, canonical_root=source)
    assert len(written) == 1 and extra_link.read_bytes() == written[0]
    assert any(line.startswith("SKIP") and "single-link" in line for line in log), log
    assert not any(line.startswith("OK") for line in log), log


def test_promotion_rechecks_canonical_drift_after_all_candidate_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import materialize_installer_engine as materializer

    source, candidate = tmp_path / "source", tmp_path / "candidate"
    _promotion_installer_source(source, stale=True, consumer_names={"agent-vault"})
    shutil.copytree(source, candidate)
    pairs = materializer.derived_file_pairs(source, candidate)
    last_target = pairs[-1][1]
    canonical = source / "libs/installer-engine/installer_engine_commands.py"
    target = candidate / "plugins/agent-vault/scripts/installer_engine_commands.py"
    expected = canonical.read_bytes()
    original_write, original_read = Path.write_bytes, Path.read_bytes
    reads, written = [], []

    def observe_read(path: Path) -> bytes:
        if path == canonical:
            reads.append(path)
        return original_read(path)

    def change_source_after_last_write(path: Path, content: bytes) -> int:
        result = original_write(path, content)
        if path == last_target:
            written.append(path)
            original_write(canonical, expected + b"\n# changed during candidate writes\n")
        return result

    monkeypatch.setattr(Path, "read_bytes", observe_read)
    monkeypatch.setattr(Path, "write_bytes", change_source_after_last_write)
    log = materializer.materialize_refs(candidate, canonical_root=source)
    assert written == [last_target]
    assert reads == [canonical, canonical, canonical]
    assert original_read(target) == expected
    assert original_read(canonical) != expected
    assert any(line.startswith("SKIP") and "canonical source changed during composition" in line for line in log), log
    assert not any(line.startswith("OK") for line in log), log


def test_development_layout_is_not_materialized_copy_qualification(fake_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    contract = sync_installer_engine.ier
    monkeypatch.setattr(contract, "ADOPTERS", sync_installer_engine.ADOPTERS)
    scripts = _mk_plugin_scripts(fake_repo, "agent-registered")
    _write_local_refs(scripts)
    for name in contract.FILES:
        (scripts / name).write_bytes(b"# stale derived native writer\n")
    assert sync_installer_engine.verify(phase="development") == []
    assert sync_installer_engine.verify(phase="materialized")
    (scripts / contract.FILES[0]).unlink()
    (scripts / contract.FILES[0]).mkdir()
    assert sync_installer_engine.verify(phase="development")


def test_sync_refuses_symlinked_canonical_engine_in_local_mode(fake_repo: Path, native_file_symlink: Callable[[Path, Path], None]) -> None:
    scripts = _mk_plugin_scripts(fake_repo, "agent-registered")
    _write_local_refs(scripts)
    real = fake_repo / "outside"
    real.mkdir()
    (real / "installer-engine.ps1").write_text("canonical ps1\n", encoding="utf-8")
    (real / "installer-engine.sh").write_text("canonical sh\n", encoding="utf-8")
    for name in ("installer-engine.ps1", "installer-engine.sh"):
        (fake_repo / "libs" / "installer-engine" / name).unlink()
        native_file_symlink(fake_repo / "libs" / "installer-engine" / name, real / name)

    with pytest.raises(RuntimeError, match="symlink -- refusing"):
        sync_installer_engine.sync()


@pytest.mark.parametrize("mode", ["canonical", "local"])
@pytest.mark.parametrize("name", sync_installer_engine.ier.SUPPORT_FILES)
@pytest.mark.parametrize("target_state", ["different", "matching", "dangling"])
def test_sync_refuses_linked_support_without_touching_target(
    fake_repo: Path, native_file_symlink: Callable[[Path, Path], None], mode: str, name: str, target_state: str,
) -> None:
    scripts = _mk_plugin_scripts(fake_repo, "agent-registered")
    writer = _write_canonical_refs if mode == "canonical" else _write_local_refs
    writer(scripts)
    canonical = fake_repo / "libs" / "installer-engine"
    with (canonical / "installer-engine.sh").open("a", encoding="utf-8") as stream:
        stream.write("# installer_dependency_policy.py\n")
    for support in sync_installer_engine.ier.SUPPORT_FILES:
        source = canonical / support
        source.write_text(f"# canonical {support}\n", encoding="utf-8")
        source.chmod(0o700)
    outside = fake_repo / "unrelated"
    outside.mkdir()
    target = outside / name
    if target_state != "dangling":
        target.write_bytes(
            (canonical / name).read_bytes() if target_state == "matching" else b"unrelated bytes\n"
        )
        target.chmod(0o600)
    destination = scripts / name
    native_file_symlink(destination, target)
    original_link = os.readlink(destination)
    before = (
        target.read_bytes(), stat.S_IMODE(target.stat().st_mode), target.stat().st_mtime_ns,
    ) if target.exists() else None

    assert sync_installer_engine.verify()
    with pytest.raises(RuntimeError, match="symlink -- refusing"):
        sync_installer_engine.sync()

    assert destination.is_symlink()
    assert os.readlink(destination) == original_link
    if before is None:
        assert not target.exists()
    else:
        assert (
            target.read_bytes(), stat.S_IMODE(target.stat().st_mode), target.stat().st_mtime_ns,
        ) == before
