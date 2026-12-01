"""Exercise the published single-script entry shape; no real user config or network."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest


HERE = Path(__file__).resolve().parent
HOSTS = ["bash", "pwsh", *(["powershell"] if os.name == "nt" else [])]


def invoke(host: str, home: Path, *, force: bool = False) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home),
           "HARNESS_REPO": "example/fixture", "KNOWLEDGE_REPO": ""}
    env.pop("GH_TOKEN", None)
    env.pop("GITHUB_TOKEN", None)
    exe = shutil.which(host)
    if host == "bash" and os.name == "nt":
        git = shutil.which("git")
        candidate = Path(git).parents[1] / "bin/bash.exe" if git else None
        exe = str(candidate) if candidate and candidate.is_file() else None
    if not exe:
        pytest.skip(f"{host} unavailable")
    if host == "bash":
        args = [exe, "-s", "--", "--root", "elsewhere", "--stage", *(["--force-new-footprint"] if force else [])]
        script = "git() { printf 'git called\\n' >> entered; return 1; }\n" + (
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
