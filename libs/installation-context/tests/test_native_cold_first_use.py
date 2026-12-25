"""Cold admission proves the ungoverned default without an admission Python."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from test_installation_mode_governance import _load_module, _write_json


SCRIPT = Path(__file__).resolve().parents[1] / "cold-first-use.ps1"
pytestmark = [
    pytest.mark.installation_context_smoke,
    pytest.mark.skipif(os.name != "nt", reason="stock Windows PowerShell cold entry"),
]


@pytest.fixture
def cold_layout(tmp_path: Path) -> tuple[Path, Path, Path, dict[str, str]]:
    profile = tmp_path / "profile"
    payload = profile / ".copilot/installed-plugins/fixture-market/agent-dispatch"
    payload.mkdir(parents=True)
    project = tmp_path / "project"
    project.mkdir()
    _write_json(profile / ".copilot/settings.json", {
        "ordinarySettings": [True, None, 1e200, {"escaped": "quote \" slash\\ newline\n"}],
        "extraKnownMarketplaces": {
            "fixture-market": {"source": {"source": "github", "repo": "example/fixture-market"}},
        },
    })
    system = Path(os.environ["SystemRoot"]) / "System32"
    environment = {
        **os.environ, "USERPROFILE": str(profile), "HOME": str(profile),
        "COPILOT_HOME": str(profile / ".copilot"), "COPILOT_PLUGIN_ROOT": str(payload),
        "PATH": os.pathsep.join((str(system), str(system / "WindowsPowerShell/v1.0"))),
    }
    for key in ("COPILOT_EXTENSIONS_CONTEXT", "COPILOT_EXTENSIONS_BOOTSTRAP_PYTHON"):
        environment.pop(key, None)
    assert shutil.which("python", path=environment["PATH"]) is None
    assert shutil.which("uv", path=environment["PATH"]) is None
    return payload, profile / ".agent-dispatch", project, environment


def run_cold(
    layout: tuple[Path, Path, Path, dict[str, str]],
) -> subprocess.CompletedProcess[str]:
    payload, legacy, project, environment = layout
    host = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    return subprocess.run(
        [str(host), "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(SCRIPT),
         "-PayloadRoot", str(payload), "-PluginId", "agent-dispatch",
         "-LegacyRoot", str(legacy), "-ProjectRoot", str(project)],
        cwd=project, env=environment, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, encoding="utf-8", timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@pytest.mark.parametrize("source_case", [
    "user", "project", "null-ref", "null-kind", "null-canonical", "null-repo",
    "empty-context",
])
def test_native_cold_provenance_matches_sdk_without_python_or_uv(
    cold_layout: tuple[Path, Path, Path, dict[str, str]], source_case: str,
) -> None:
    payload, legacy, project, environment = cold_layout
    if source_case == "empty-context":
        environment["COPILOT_EXTENSIONS_CONTEXT"] = ""
    elif source_case == "project":
        source = {"kind": "github", "repo": "https://GitHub.com/Example/Fixture-Market.git", "ref": "caf\u00e9"}
        declaration = {"extraKnownMarketplaces": {"fixture-market": {"source": source}}}
        _write_json(Path(environment["COPILOT_HOME"]) / "settings.json", declaration)
        _write_json(project / ".github/copilot/settings.json", declaration)
    elif source_case.startswith("null-"):
        settings = Path(environment["COPILOT_HOME"]) / "settings.json"
        document = json.loads(settings.read_text(encoding="utf-8"))
        descriptor = document["extraKnownMarketplaces"]["fixture-market"]["source"]
        descriptor[source_case.removeprefix("null-")] = None
        if source_case == "null-repo":
            descriptor["url"] = "example/fixture-market"
        _write_json(settings, document)
    result = run_cold(cold_layout)
    assert result.returncode == 0, result.stdout + result.stderr
    actual = json.loads(result.stdout)
    assert actual["supported"] is True
    sdk = _load_module(native_environment=True)
    expected = sdk.resolve_context(
        payload_root=payload, plugin_id="agent-dispatch", project_root=project,
        copilot_home=environment["COPILOT_HOME"], environment=environment,
    )
    assert actual["provenance"] == {key: expected[key] for key in (
        "source", "sourceFingerprint", "marketplaceId", "pluginId", "payloadRoot", "locator",
    )}
    reference = sdk.resolve_runtime_deployment(
        payload_root=payload, plugin_id="agent-dispatch", project_root=project,
        legacy_root=legacy, copilot_home=environment["COPILOT_HOME"], environment=environment,
    )
    for key in ("status", "actualMode", "runtimeRoot", "marketplaceId"):
        assert actual["admission"][key] == reference[key]
    assert actual["admission"]["deployment"]["allowPluginPublication"] is True
    assert not legacy.exists()
    assert not (legacy.parent / ".copilot-extensions").exists()


@pytest.mark.parametrize("entry", [
    ".copilot-extensions/installation-mode.json",
    ".copilot-extensions/marketplaces",
    ".copilot-extensions/maintenance",
    ".agent-dispatch/.installation-ownership.json",
    ".agent-dispatch/runtime-deployment.json",
    "context",
])
def test_native_cold_existing_authority_requires_full_sdk_without_writes(
    cold_layout: tuple[Path, Path, Path, dict[str, str]], entry: str,
) -> None:
    payload, legacy, _project, environment = cold_layout
    if entry == "context":
        environment["COPILOT_EXTENSIONS_CONTEXT"] = str(payload / "foreign-context.json")
    else:
        path = legacy.parent / entry
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("unparsed existing authority", encoding="utf-8")
    before = {path: path.read_bytes() for path in legacy.parent.rglob("*") if path.is_file()}
    result = run_cold(cold_layout)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout) == {"supported": False}
    assert {path: path.read_bytes() for path in legacy.parent.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize("reason", [
    "duplicate", "case-conflict", "project-conflict", "malformed",
    "trailing-document", "trailing-comma", "leading-zero", "incomplete-exponent",
    "unused-source-case-conflict", "unused-settings-case-conflict",
    "nested-case-conflict", "unselected-marketplace-case-conflict", "nul-ref",
])
def test_native_cold_source_refusal_precedes_writes(
    cold_layout: tuple[Path, Path, Path, dict[str, str]], reason: str,
) -> None:
    _payload, legacy, project, environment = cold_layout
    settings = Path(environment["COPILOT_HOME"]) / "settings.json"
    if reason in {"duplicate", "case-conflict"}:
        source = '"source":"github","repo":"example/fixture-market"'
        source += ',"' + ("repo" if reason == "duplicate" else "Repo") + '":"other/source"'
        settings.write_text(
            '{"extraKnownMarketplaces":{"fixture-market":{"source":{' + source + "}}}}",
            encoding="utf-8",
        )
    elif reason == "project-conflict":
        _write_json(project / ".github/copilot/settings.json", {
            "extraKnownMarketplaces": {
                "fixture-market": {"source": {"source": "github", "repo": "other/source"}},
            },
        })
    elif reason == "malformed":
        settings.write_text('{"extraKnownMarketplaces":', encoding="utf-8")
    elif reason in {
        "unused-source-case-conflict", "unused-settings-case-conflict",
        "nested-case-conflict", "unselected-marketplace-case-conflict", "nul-ref",
    }:
        document = json.loads(settings.read_text(encoding="utf-8"))
        marketplaces = document["extraKnownMarketplaces"]
        descriptor = marketplaces["fixture-market"]["source"]
        if reason == "nul-ref":
            descriptor["ref"] = "\0"
        elif reason == "unused-source-case-conflict":
            descriptor.update(unused=1, UNUSED=2)
        elif reason == "unused-settings-case-conflict":
            document.update(unused=1, UNUSED=2)
        elif reason == "nested-case-conflict":
            document["ordinarySettings"] = [{"unused": 1, "UNUSED": 2}]
        else:
            marketplaces.update(other={}, OTHER={})
        _write_json(settings, document)
        sdk = _load_module(native_environment=True)
        with pytest.raises(sdk.InstallationContextError, match=(
            "may not contain NUL" if reason == "nul-ref" else "differ only by case"
        )):
            sdk.resolve_context(
                payload_root=_payload, plugin_id="agent-dispatch", project_root=project,
                copilot_home=environment["COPILOT_HOME"], environment=environment,
            )
    else:
        content = settings.read_text(encoding="utf-8")
        content = {
            "trailing-document": content + "{}",
            "trailing-comma": content.rstrip()[:-1] + ",}",
            "leading-zero": content.rstrip()[:-1] + ',"unused":01}',
            "incomplete-exponent": content.rstrip()[:-1] + ',"unused":1e}',
        }[reason]
        settings.write_text(content, encoding="utf-8")
    result = run_cold(cold_layout)
    assert result.returncode != 0, result.stdout + result.stderr
    expected = {
        "duplicate": "duplicate JSON keys",
        "case-conflict": "case-conflicting JSON keys",
        "project-conflict": "Conflicting marketplace source declarations",
        "malformed": "incomplete JSON",
        "trailing-document": "trailing JSON input",
        "trailing-comma": "JSON object key",
        "leading-zero": "strict JSON syntax",
        "incomplete-exponent": "strict JSON syntax",
        "unused-source-case-conflict": "case-conflicting JSON keys",
        "unused-settings-case-conflict": "case-conflicting JSON keys",
        "nested-case-conflict": "case-conflicting JSON keys",
        "unselected-marketplace-case-conflict": "case-conflicting JSON keys",
        "nul-ref": "may not contain NUL",
    }
    assert expected[reason] in result.stderr, result.stderr
    assert not legacy.exists()
    assert not (legacy.parent / ".copilot-extensions").exists()


@pytest.mark.parametrize("metadata,duplicate", [
    ('"__type":"first"', False),
    ('"__type":null', False),
    ('"__type":"first","__type":"second"', True),
    ('"__type":"first","__ty\\u0070e":"second"', True),
])
def test_native_cold_type_metadata_stays_with_full_sdk(
    cold_layout: tuple[Path, Path, Path, dict[str, str]], metadata: str, duplicate: bool,
) -> None:
    payload, legacy, project, environment = cold_layout
    settings = Path(environment["COPILOT_HOME"]) / "settings.json"
    original = settings.read_text(encoding="utf-8")
    settings.write_text("{" + metadata + "," + original[1:], encoding="utf-8")
    result = run_cold(cold_layout)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout) == {"supported": False}
    sdk = _load_module(native_environment=True)
    if duplicate:
        with pytest.raises(sdk.InstallationContextError, match=r"[Dd]uplicate.*__type"):
            sdk.read_json(settings)
    else:
        resolved = sdk.resolve_context(
            payload_root=payload, plugin_id="agent-dispatch", project_root=project,
            copilot_home=environment["COPILOT_HOME"], environment=environment,
        )
        assert resolved["source"]["canonical"] == "github:example/fixture-market"
    assert not legacy.exists()
    assert not (legacy.parent / ".copilot-extensions").exists()


def test_native_cold_path_normalization_preserves_drive_roots(tmp_path: Path) -> None:
    harness = tmp_path / "paths.ps1"
    harness.write_text(
        r"""
param([string]$Source, [string]$Root)
$ErrorActionPreference = 'Stop'
$tokens = $null
$errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($Source, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw 'SDK source did not parse.' }
$function = $ast.Find({
    param($node)
    $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -ceq 'Get-ColdPath'
}, $true)
if ($null -eq $function) { throw 'SDK path normalizer is unavailable.' }
. ([scriptblock]::Create($function.Extent.Text))
$drive = [IO.Path]::GetPathRoot($Root)
@{
    drive = Get-ColdPath $drive
    dotted = Get-ColdPath (Join-Path $drive '.')
    directory = Get-ColdPath ($Root + '\')
} | ConvertTo-Json -Compress
""",
        encoding="utf-8",
    )
    host = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run(
        [str(host), "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(harness),
         "-Source", str(SCRIPT), "-Root", str(tmp_path)],
        capture_output=True, text=True, encoding="utf-8", timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    paths = json.loads(result.stdout)
    assert paths["drive"] == tmp_path.anchor
    assert paths["dotted"] == tmp_path.anchor
    assert paths["directory"] == str(tmp_path)
