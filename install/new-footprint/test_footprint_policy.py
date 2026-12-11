"""Exercise the published single-script entry shape; no real user config or network."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest


HERE = Path(__file__).resolve().parent
HOSTS = ["bash", "pwsh", *(["powershell"] if os.name == "nt" else [])]


def invoke(host: str, home: Path, *, force: bool = False, token: bool = False,
           bash_git: str = "printf 'git called\\n' >> entered; return 1;",
           extra_env: dict[str, str | None] | None = None) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home),
           "HARNESS_REPO": "example/fixture", "KNOWLEDGE_REPO": ""}
    env.pop("GH_TOKEN", None)
    env.pop("GITHUB_TOKEN", None)
    if token:
        env["GH_TOKEN"] = "fixture-token"
    for name, value in (extra_env or {}).items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value
    exe = shutil.which(host)
    if host == "bash" and os.name == "nt":
        git = shutil.which("git")
        candidate = Path(git).parents[1] / "bin/bash.exe" if git else None
        exe = str(candidate) if candidate and candidate.is_file() else None
    if not exe:
        pytest.skip(f"{host} unavailable")
    if host == "bash":
        args = [exe, "-s", "--", "--root", "elsewhere", "--stage", *(["--force-new-footprint"] if force else [])]
        script = f"git() {{ {bash_git} }}\n" + (
            HERE / "bootstrap.sh"
        ).read_text(encoding="utf-8")
    else:
        env["FIXTURE_ENTRY"] = str(HERE / "bootstrap.ps1")
        script = ""
        args = [exe, "-NoProfile", "-NonInteractive", "-Command",
                "function git { [IO.File]::AppendAllText((Join-Path $pwd 'entered'), 'git'); "
                "$global:LASTEXITCODE = 1 }; "
                "& ([scriptblock]::Create([IO.File]::ReadAllText($env:FIXTURE_ENTRY))) "
                "-Root elsewhere -Stage" + (" -ForceNewFootprint" if force else "")]
    return subprocess.run(args, input=script, capture_output=True, text=True, cwd=home, env=env,
                          timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize("preexisting", [False, True])
def test_opt_in_is_required_persistent_and_idempotent(tmp_path: Path, host: str, preexisting: bool) -> None:
    directory = tmp_path / ".copilot-extensions"
    policy = directory / "install-footprint"
    sentinel = tmp_path / "entered"
    other = tmp_path / "elsewhere/install-footprint"
    other.parent.mkdir()
    other.write_bytes(b"new\n")
    if preexisting:
        directory.mkdir()
        policy.write_bytes(b"legacy\r\n")
    denied = invoke(host, tmp_path)
    assert denied.returncode and "not enabled" in denied.stderr
    assert not sentinel.exists()
    if preexisting:
        assert policy.read_bytes() == b"legacy\r\n"
    else:
        assert not directory.exists()

    accepted = invoke(host, tmp_path, force=True)
    assert accepted.returncode and "Git could not read" in accepted.stderr
    assert sentinel.exists() and policy.read_bytes() == b"new\n"
    timestamp = policy.stat().st_mtime_ns
    for force in (False, True):
        sentinel.unlink()
        result = invoke(host, tmp_path, force=force)
        assert result.returncode and sentinel.exists() and "Git could not read" in result.stderr
        assert policy.stat().st_mtime_ns == timestamp
    assert list(directory.iterdir()) == [policy]
    assert other.read_bytes() == b"new\n"


@pytest.mark.parametrize("host", HOSTS)
def test_force_does_not_overwrite_unknown_policy(tmp_path: Path, host: str) -> None:
    policy = tmp_path / ".copilot-extensions/install-footprint"
    policy.parent.mkdir()
    policy.write_bytes(b"new\x00\n")
    refused = invoke(host, tmp_path, force=True)
    assert refused.returncode and "footprint selector" in refused.stderr
    assert not (tmp_path / "entered").exists()
    assert policy.read_bytes() == b"new\x00\n"


@pytest.mark.parametrize("inherited", [None, "'core.example=1'"])
def test_bash_token_helper_keeps_git_config_parameters_parseable(tmp_path: Path, inherited: str | None) -> None:
    probe = ("GIT_CONFIG_NOSYSTEM=1 command git config --get-all credential.https://github.com.helper "
             "> helpers 2> errors; GIT_CONFIG_NOSYSTEM=1 command git config --get core.example > inherited "
             "2>> errors; printf 'git called\\n' >> entered; return 1;")
    result = invoke("bash", tmp_path, force=True, token=True, bash_git=probe,
                    extra_env={"GIT_CONFIG_PARAMETERS": inherited, "XDG_CONFIG_HOME": None,
                               "GIT_CONFIG_GLOBAL": None, "GIT_CONFIG_COUNT": None})
    assert result.returncode and "Git could not read" in result.stderr
    assert (tmp_path / "errors").read_text() == ""
    assert (tmp_path / "helpers").read_text().splitlines() == ["", "!gh auth git-credential"]
    assert (tmp_path / "inherited").read_text().strip() == ("1" if inherited else "")


@pytest.mark.parametrize("host", [h for h in HOSTS if h != "bash"])
def test_e19_bootstrap_ps1_removes_git_env_vars_without_empty_string_poisoning(
    tmp_path: Path, host: str,
) -> None:
    """E19: bootstrap.ps1 genuinely removes GIT_* vars instead of setting them to empty strings."""
    exe = shutil.which(host)
    if not exe:
        pytest.skip(f"{host} unavailable")
    real_git = shutil.which("git")
    if not real_git:
        pytest.skip("git unavailable")

    policy_dir = tmp_path / ".copilot-extensions"
    policy_dir.mkdir()
    (policy_dir / "install-footprint").write_bytes(b"new\n")

    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "HARNESS_REPO": "example/fixture",
        "KNOWLEDGE_REPO": "",
        "GIT_INDEX_FILE": "foreign-index-fixture",
        "FIXTURE_ENTRY": str(HERE / "bootstrap.ps1"),
        "FIXTURE_REAL_GIT": real_git,
        "FIXTURE_PROBE_REPO": str(tmp_path / "probe-repo"),
    }
    for key in ("GIT_CONFIG", "GIT_DIR", "GIT_WORK_TREE", "GH_TOKEN", "GITHUB_TOKEN"):
        env.pop(key, None)

    ps_command = r"""
$ErrorActionPreference = 'Stop'
$inside = @()
function git {
    foreach ($k in @('GIT_CONFIG', 'GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE')) {
        if (Test-Path -LiteralPath "Env:$k") {
            throw "Unexpected present env var during git: $k=$([Environment]::GetEnvironmentVariable($k))"
        }
    }
    & $env:FIXTURE_REAL_GIT -c core.hooksPath=NUL init --quiet $env:FIXTURE_PROBE_REPO
    if ($LASTEXITCODE -ne 0) { throw "Real git init failed with exit $LASTEXITCODE" }
    $global:LASTEXITCODE = 1
}
$failedAsExpected = $false
try {
    & ([scriptblock]::Create([IO.File]::ReadAllText($env:FIXTURE_ENTRY))) -Root elsewhere -Stage
} catch {
    if ($_.Exception.Message -like 'Git could not read*') { $failedAsExpected = $true }
    else { throw }
}
if (-not $failedAsExpected) { throw 'Expected bootstrap preflight refusal' }
foreach ($k in @('GIT_CONFIG', 'GIT_DIR', 'GIT_WORK_TREE')) {
    if (Test-Path -LiteralPath "Env:$k") {
        throw "Unset var poisoned after finally: $k=$([Environment]::GetEnvironmentVariable($k))"
    }
}
if ($env:GIT_INDEX_FILE -cne 'foreign-index-fixture') {
    throw "Saved GIT_INDEX_FILE not restored: $($env:GIT_INDEX_FILE)"
}
Write-Output 'E19_OK'
"""
    completed = subprocess.run(
        [exe, "-NoProfile", "-NonInteractive", "-Command", ps_command],
        capture_output=True, text=True, cwd=tmp_path, env=env, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert completed.returncode == 0, f"stdout={completed.stdout!r} stderr={completed.stderr!r}"
    assert "E19_OK" in completed.stdout
    assert (tmp_path / "probe-repo" / ".git").is_dir()
