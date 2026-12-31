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


@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize("remote", [
    "https://example.visualstudio.com/DefaultCollection/project/_git/records",
    "https://example.visualstudio.com/DefaultCollection/project/_git/_optimized/records",
    "https://example.visualstudio.com/project/_git/_optimized/records",
    "https://dev.azure.com/example/project/_git/_optimized/records",
])
def test_bootstrap_preflight_accepts_azure_repos_defaultcollection_and_optimized_urls(
    tmp_path: Path, host: str, remote: str,
) -> None:
    result = invoke(host, tmp_path, force=True, extra_env={"HARNESS_REPO": remote})
    assert result.returncode and "Git could not read" in result.stderr
    assert (tmp_path / "entered").exists()


@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize("bad_remote", [
    "https://example.visualstudio.com/OtherCollection/project/_git/records",
    "https://dev.azure.com/DefaultCollection/example/project/_git/records",
    "https://dev.azure.com/example/project/_git/other/records",
])
def test_bootstrap_preflight_rejects_invalid_azure_repos_urls(
    tmp_path: Path, host: str, bad_remote: str,
) -> None:
    result = invoke(host, tmp_path, force=True, extra_env={"HARNESS_REPO": bad_remote})
    assert result.returncode and not (tmp_path / "entered").exists()


def _invoke_with_stub_uv(
    host: str, home: Path, *, extra_args: list[str], extra_env: dict[str, str | None] | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    policy_dir = home / ".copilot-extensions"
    policy_dir.mkdir(exist_ok=True)
    (policy_dir / "install-footprint").write_bytes(b"new\n")
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home),
           "HARNESS_REPO": "", "KNOWLEDGE_REPO": ""}
    for key in ("GH_TOKEN", "GITHUB_TOKEN", "UV_DEFAULT_INDEX", "UV_INDEX_URL", "PIP_INDEX_URL",
                "UV_PYTHON_INSTALL_MIRROR", "UV_INSTALLER_GITHUB_BASE_URL", "npm_config_registry",
                "NPM_CONFIG_REGISTRY", "UV_CONFIG_FILE", "UV_NO_CONFIG", "UV_INDEX",
                "UV_EXTRA_INDEX_URL", "UV_FIND_LINKS", "UV_INSECURE_HOST", "UV_NO_INDEX",
                "PIP_CONFIG_FILE", "PIP_EXTRA_INDEX_URL", "PIP_FIND_LINKS", "PIP_TRUSTED_HOST",
                "PIP_NO_INDEX", "COPILOT_EXTENSIONS_FEED_PROXY", "COPILOT_EXTENSIONS_TOOLCHAIN_CONFIG"):
        env.pop(key, None)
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
    run_cwd = cwd or home
    if host == "bash":
        # Invoke the real file so BASH_SOURCE[0] resolves local driver.py without network git clone.
        stub = (
            "uv() { printf 'UV_DEFAULT_INDEX=%s\\nPIP_INDEX_URL=%s\\nUV_PYTHON_INSTALL_MIRROR=%s\\nARGS=%s\\n' "
            "\"${UV_DEFAULT_INDEX:-}\" \"${PIP_INDEX_URL:-}\" \"${UV_PYTHON_INSTALL_MIRROR:-}\" \"$*\"; return 0; }\n"
            "command() { if [[ $1 == -v && $2 == uv ]]; then return 0; fi; builtin command \"$@\"; }\n"
            f"source {str(HERE / 'bootstrap.sh')!r} "
            + " ".join(repr(arg) for arg in extra_args)
        )
        args = [exe, "-c", stub]
        script = ""
    else:
        env["FIXTURE_ENTRY"] = str(HERE / "bootstrap.ps1")
        arg_expr = " ".join(extra_args)
        # Put a stub uv.cmd on PATH so Get-Command uv -CommandType Application succeeds offline.
        bin_dir = home / ".stub-bin"
        bin_dir.mkdir(exist_ok=True)
        (bin_dir / "uv.cmd").write_text("@echo off\r\nexit /b 0\r\n", encoding="ascii")
        env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
        ps_cmd = (
            "$ErrorActionPreference = 'Stop'; "
            "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); "
            "function uv { "
            "Write-Output ('UV_DEFAULT_INDEX=' + $env:UV_DEFAULT_INDEX); "
            "Write-Output ('PIP_INDEX_URL=' + $env:PIP_INDEX_URL); "
            "Write-Output ('UV_PYTHON_INSTALL_MIRROR=' + $env:UV_PYTHON_INSTALL_MIRROR); "
            "Write-Output ('ARGS=' + ($args -join ' ')); "
            "$global:LASTEXITCODE = 0 }; "
            f"& $env:FIXTURE_ENTRY {arg_expr}; "
            "Write-Output ('AFTER_UV_DEFAULT_INDEX=' + $env:UV_DEFAULT_INDEX); "
            "Write-Output ('AFTER_UV_PYTHON_INSTALL_MIRROR=' + $env:UV_PYTHON_INSTALL_MIRROR)"
        )
        args = [exe, "-NoProfile", "-NonInteractive", "-Command", ps_cmd]
        script = ""
    return subprocess.run(args, input=script, capture_output=True, text=True, encoding="utf-8", cwd=run_cwd, env=env,
                          timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize("source_kind", [
    "footprint_json", "footprint_json_unicode", "registry_yaml", "registry_yaml_unicode",
    "legacy_yaml", "legacy_yaml_unindented",
])
def test_bootstrap_reuses_existing_configured_srcroot(
    tmp_path: Path, host: str, source_kind: str,
) -> None:
    import json

    dir_name = "d\u00e9veloppement" if source_kind.endswith("_unicode") else "custom-workspace"
    configured = tmp_path / dir_name
    configured.mkdir()
    root = tmp_path / "ce-root"
    if source_kind in {"footprint_json", "footprint_json_unicode"}:
        (root / "registry").mkdir(parents=True)
        # Default json.dumps(..., ensure_ascii=True) writes \u00e9 escapes like first_registration().
        (root / "registry" / "footprint.json").write_text(
            json.dumps({"schema": "copilot-extensions.suite-footprint", "version": 1,
                        "root": str(root), "default_project": "demo", "srcroot": str(configured)}),
            encoding="utf-8",
        )
    elif source_kind == "registry_yaml":
        (root / "registry").mkdir(parents=True)
        (root / "registry" / "config.yaml").write_text(f"srcroot: '{configured}'\n", encoding="utf-8")
    elif source_kind == "registry_yaml_unicode":
        (root / "registry").mkdir(parents=True)
        # Double-quoted YAML scalar with \u00e9 escape (same escape form yaml.safe_dump produces).
        (root / "registry" / "config.yaml").write_text(f"srcroot: {json.dumps(str(configured))}\n", encoding="utf-8")
    elif source_kind == "legacy_yaml":
        (tmp_path / ".agent-worktrees").mkdir(parents=True)
        (tmp_path / ".agent-worktrees" / "config.yaml").write_text(
            f"source_roots:\n  - {json.dumps(str(configured))}\n", encoding="utf-8",
        )
    else:
        (tmp_path / ".agent-worktrees").mkdir(parents=True)
        (tmp_path / ".agent-worktrees" / "config.yaml").write_text(
            f"source_roots:\n- {configured}\n", encoding="utf-8",
        )
    extra_args = (["--root", str(root)] if host == "bash" else ["-Root", f"'{root}'"])
    result = _invoke_with_stub_uv(host, tmp_path, extra_args=extra_args)
    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert f"--srcroot {configured}" in result.stdout


@pytest.mark.parametrize("host", HOSTS)
def test_bootstrap_feed_proxy_validates_propagates_and_rejects_conflicts(tmp_path: Path, host: str) -> None:
    root = tmp_path / "ce-root"
    feed = "https://packages.example.invalid/pypi/simple/"
    ok_args = (
        ["--root", str(root), "--feed-proxy", feed]
        if host == "bash"
        else ["-Root", f"'{root}'", "-FeedProxy", f"'{feed}'"]
    )
    ok = _invoke_with_stub_uv(host, tmp_path, extra_args=ok_args)
    assert ok.returncode == 0, f"stdout={ok.stdout!r} stderr={ok.stderr!r}"
    assert f"UV_DEFAULT_INDEX={feed}" in ok.stdout
    assert f"PIP_INDEX_URL={feed}" in ok.stdout
    assert f"--feed-proxy {feed}" in ok.stdout
    if host != "bash":
        assert "AFTER_UV_DEFAULT_INDEX=\n" in ok.stdout

    conflict = _invoke_with_stub_uv(
        host, tmp_path, extra_args=ok_args,
        extra_env={"UV_DEFAULT_INDEX": "https://other.example.invalid/simple/"},
    )
    assert conflict.returncode != 0 and "conflicts with selected package feed proxy" in conflict.stderr

    for alt_key in ("UV_EXTRA_INDEX_URL", "UV_INDEX", "UV_CONFIG_FILE"):
        rejected = _invoke_with_stub_uv(
            host, tmp_path, extra_args=ok_args,
            extra_env={alt_key: "https://other.example.invalid/alt/"},
        )
        assert rejected.returncode != 0 and "reconciliation" in rejected.stderr

    bad_args = (
        ["--root", str(root), "--feed-proxy", "http://insecure.example.invalid/simple/"]
        if host == "bash"
        else ["-Root", f"'{root}'", "-FeedProxy", "'http://insecure.example.invalid/simple/'"]
    )
    bad = _invoke_with_stub_uv(host, tmp_path, extra_args=bad_args)
    assert bad.returncode != 0 and "HTTPS" in bad.stderr


@pytest.mark.parametrize("host", HOSTS)
def test_bootstrap_local_repo_autodiscovers_toolchain_conf_and_parent_srcroot(
    tmp_path: Path, host: str,
) -> None:
    root = tmp_path / "ce-root"
    parent_src = tmp_path / "dev-repos"
    local_repo = parent_src / "sample-harness"
    (local_repo / ".copilot-extensions").mkdir(parents=True)
    feed = "https://packages.example.invalid/pypi/simple/"
    mirror = "https://packages.example.invalid/python/"
    tc = local_repo / ".copilot-extensions" / "toolchain.conf"
    tc.write_text(
        f"schema=1\npython_index_url={feed}\npython_install_mirror={mirror}\n",
        encoding="ascii",
    )

    extra_args = (
        ["--root", str(root), "--repo", "."]
        if host == "bash"
        else ["-Root", f"'{root}'", "-Repo", "."]
    )
    result = _invoke_with_stub_uv(host, tmp_path, extra_args=extra_args, cwd=local_repo)
    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert f"UV_DEFAULT_INDEX={feed}" in result.stdout
    assert f"PIP_INDEX_URL={feed}" in result.stdout
    assert f"UV_PYTHON_INSTALL_MIRROR={mirror}" in result.stdout
    assert "--toolchain-config" in result.stdout
    assert "toolchain.conf" in result.stdout
    if host != "bash":
        assert "AFTER_UV_PYTHON_INSTALL_MIRROR=" in result.stdout and mirror not in result.stdout.split("AFTER_UV_PYTHON_INSTALL_MIRROR=")[-1]
    # When no srcroot is configured, a local checkout outside HOME defaults srcroot to its parent.
    assert "dev-repos" in result.stdout

    # Supplying --feed-proxy with a local repo checkout still discovers and merges toolchain.conf.
    both_args = (
        ["--root", str(root), "--repo", ".", "--feed-proxy", feed]
        if host == "bash"
        else ["-Root", f"'{root}'", "-Repo", ".", "-FeedProxy", f"'{feed}'"]
    )
    both = _invoke_with_stub_uv(host, tmp_path, extra_args=both_args, cwd=local_repo)
    assert both.returncode == 0, f"stdout={both.stdout!r} stderr={both.stderr!r}"
    assert f"--feed-proxy {feed}" in both.stdout
    assert "--toolchain-config" in both.stdout
    assert f"UV_PYTHON_INSTALL_MIRROR={mirror}" in both.stdout

