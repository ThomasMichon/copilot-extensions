"""Windows venv construction resolves a concrete managed patch before signed-base and uv selection."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from test_managed_venv_construction import _environment, _powershell, _quote, _uv
from test_native_helper_python_binding import _materialized_engine


def _entry(version: str, implementation: str = "cpython", variant: str = "default") -> dict[str, object]:
    major, minor, patch = (int(part) for part in version.split("."))
    return {"version": version, "implementation": implementation, "variant": variant,
            "version_parts": {"major": major, "minor": minor, "patch": patch}, "path": None}


@pytest.mark.parametrize("host", ["pwsh", "powershell.exe"])
@pytest.mark.parametrize("installed", [True, False])
def test_powershell_constructor_requests_exact_patch_instead_of_untrusted_minor_link(
    tmp_path: Path, host: str, installed: bool,
) -> None:
    engine = _materialized_engine(tmp_path)
    uv, trace, slot = _uv(tmp_path)
    # A large download catalogue: only installed patches may cost a `uv python find`.
    listing = [*(_entry(f"3.11.{patch}") for patch in range(30, 100)), _entry("3.11.18"), _entry("3.11.7"),
               _entry("3.11.20", "pypy"), _entry("3.11.19", variant="freethreaded"), _entry("3.12.30")]
    installed_patches = "3.11.7,3.11.18,3.11.19,3.11.20,3.12.30" if installed else "3.12.30"
    result = _powershell(host, tmp_path, f"""
. {_quote(engine / 'installer-engine.ps1')}
$env:OS='Windows_NT'
function Get-InstallerManagedSignedBasePython {{ return $null }}
function Write-Warn {{ param($Message) }}
$accepted=New-SignedVenv -VenvDir {_quote(slot)} -VenvPython {_quote(slot / 'Scripts/python.exe')} `
    -PythonVersion '3.11' -UvCommand {_quote(uv)} -WithoutPip
if (-not $accepted) {{ exit 1 }}
""", {**_environment(trace, slot, "untrusted"), "FIXTURE_UV_LIST": json.dumps(listing),
      "FIXTURE_INSTALLED_PATCHES": installed_patches})
    calls = [json.loads(line) for line in trace.read_text().splitlines()]
    requested = [call[call.index("--python") + 1] for call in calls if call[0] == "venv"]
    assert all("--managed-python" in call for call in calls if call[0] == "venv")
    assert not any(call[:2] == ["python", "dir"] for call in calls)
    assert ["python", "list", "3.11", "--managed-python", "--only-installed", "--all-versions",
            "--output-format", "json"] in calls
    # Clean installed discovery is authoritative: the download metadata is never consulted.
    assert not any("--only-downloads" in call for call in calls)
    # Spawn count: a cold host runs no patch lookup; a warm host validates only the highest installed patch.
    finds = [call for call in calls if call[:2] == ["python", "find"] and call[-1].startswith("3.11.")]
    assert len(finds) == (1 if installed else 0), calls
    # A single uv venv attempt: the exact patch is chosen up front, never by retrying after a refusal.
    if installed:
        assert result.returncode == 0, result.stdout + result.stderr
        assert requested == ["3.11.18"]
    else:
        assert result.returncode == 1, result.stdout + result.stderr
        assert requested == ["3.11"]


@pytest.mark.parametrize("host", ["pwsh", "powershell.exe"])
@pytest.mark.parametrize("refusal", ["exit", "warning"])
def test_powershell_constructor_falls_back_to_download_metadata_when_installed_discovery_is_refused(
    tmp_path: Path, host: str, refusal: str,
) -> None:
    # RedirectionGuard on the minor-version junction can fail installed discovery or hide its
    # patches behind an os error 448 warning; the bundled download metadata still finds them.
    engine = _materialized_engine(tmp_path)
    uv, trace, slot = _uv(tmp_path)
    listing = [_entry("3.11.20"), _entry("3.11.18"), _entry("3.11.7")]
    result = _powershell(host, tmp_path, f"""
. {_quote(engine / 'installer-engine.ps1')}
$env:OS='Windows_NT'
function Get-InstallerManagedSignedBasePython {{ return $null }}
function Write-Warn {{ param($Message) }}
$accepted=New-SignedVenv -VenvDir {_quote(slot)} -VenvPython {_quote(slot / 'Scripts/python.exe')} `
    -PythonVersion '3.11' -UvCommand {_quote(uv)} -WithoutPip
if (-not $accepted) {{ exit 1 }}
""", {**_environment(trace, slot, "untrusted"), "FIXTURE_UV_LIST": json.dumps(listing),
      "FIXTURE_INSTALLED_PATCHES": "3.11.7,3.11.18", "FIXTURE_INSTALLED_REFUSAL": refusal})
    assert result.returncode == 0, result.stdout + result.stderr
    calls = [json.loads(line) for line in trace.read_text().splitlines()]
    assert not any(call[:2] == ["python", "dir"] for call in calls)
    assert ["python", "list", "3.11", "--managed-python", "--only-downloads", "--all-versions",
            "--output-format", "json"] in calls
    assert [call[-1] for call in calls if call[:2] == ["python", "find"]] == ["3.11.20", "3.11.18"]
    assert [call[call.index("--python") + 1] for call in calls if call[0] == "venv"] == ["3.11.18"]


@pytest.mark.parametrize("host", ["pwsh", "powershell.exe"])
@pytest.mark.parametrize("minor, patch", [("3.11", "3.11.18"), ("3.12", "3.12.13"), ("3.13", "3.13.5")])
def test_powershell_constructor_resolves_any_minor_before_signed_base_and_uv(
    tmp_path: Path, host: str, minor: str, patch: str,
) -> None:
    engine = _materialized_engine(tmp_path)
    uv, trace, slot = _uv(tmp_path)
    signed_requests = tmp_path / "signed-requests.txt"
    listing = [_entry(f"{minor}.99"), _entry(patch), _entry(f"{minor}.1")]
    result = _powershell(host, tmp_path, f"""
. {_quote(engine / 'installer-engine.ps1')}
$env:OS='Windows_NT'
function Get-InstallerManagedSignedBasePython {{
    param($MinimumVersion, $UvCommand, $PythonVersion)
    Add-Content -LiteralPath {_quote(signed_requests)} -Value $PythonVersion
    return $null
}}
function Write-Warn {{ param($Message) }}
$accepted=New-SignedVenv -VenvDir {_quote(slot)} -VenvPython {_quote(slot / 'Scripts/python.exe')} `
    -PythonVersion {_quote(minor)} -UvCommand {_quote(uv)} -WithoutPip
if (-not $accepted) {{ exit 1 }}
""", {**_environment(trace, slot, "selected"), "FIXTURE_UV_LIST": json.dumps(listing),
      "FIXTURE_INSTALLED_PATCHES": f"{minor}.1,{patch}"})
    assert result.returncode == 0, result.stdout + result.stderr
    calls = [json.loads(line) for line in trace.read_text().splitlines()]
    construction = [call for call in calls if call[0] == "venv"]
    assert [call[call.index("--python") + 1] for call in construction] == [patch]
    assert signed_requests.read_text().split() == [patch]
    resolve = ["python", "list", minor, "--managed-python", "--only-installed", "--all-versions",
               "--output-format", "json"]
    assert calls.index(resolve) < calls.index(construction[0])


@pytest.mark.parametrize("host", ["pwsh", "powershell.exe"])
def test_powershell_constructor_reuses_existing_venv_without_calling_uv(
    tmp_path: Path, host: str,
) -> None:
    engine = _materialized_engine(tmp_path)
    uv, trace, slot = _uv(tmp_path)
    (slot / "Scripts").mkdir(parents=True)
    (slot / "Scripts" / "python.exe").write_text("fixture", encoding="utf-8")
    (slot / "pyvenv.cfg").write_text("fixture", encoding="utf-8")
    result = _powershell(host, tmp_path, f"""
. {_quote(engine / 'installer-engine.ps1')}
$env:OS='Windows_NT'
function Get-AuthenticodeSignature {{ [pscustomobject]@{{Status='Valid'}} }}
function Write-Warn {{ param($Message) }}
$accepted=New-SignedVenv -VenvDir {_quote(slot)} -VenvPython {_quote(slot / 'Scripts/python.exe')} `
    -PythonVersion '3.11' -UvCommand {_quote(uv)} -WithoutPip
if (-not $accepted) {{ exit 1 }}
""", _environment(trace, slot, "selected"))
    assert result.returncode == 0, result.stdout + result.stderr
    assert not trace.exists()
