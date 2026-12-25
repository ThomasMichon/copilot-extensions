"""Fresh source witnesses must publish the command they subsequently exercise."""

import argparse
import os
from pathlib import Path
import shutil
import subprocess

import pytest

SCENARIO = Path(__file__).resolve().parents[1] / "scenarios" / "merged-dev-runtime" / "scenario.sh"


@pytest.mark.skipif(os.name == "nt", reason="native POSIX scenario")
@pytest.mark.parametrize(("plugin", "installer", "action"), [
    ("agent-bridge", "install.sh", "install"),
    ("agent-codespaces", "install.sh", "install"),
    ("agent-containers", "init.sh", "provision"),
    ("agent-mcp", "init.sh", "provision"),
    ("agent-machines", "init.sh", "provision"),
    ("agent-ssh", "install.sh", "provision"),
    ("agent-pull-requests", "install.sh", "provision"),
    ("agent-worktrees", "install.sh", "provision"),
    ("agent-dispatch", "install.sh", "install"),
    ("agent-index", "install.sh", "install"),
    ("agent-logger", "install.sh", "provision"),
    ("agent-vault", "install.sh", "provision"),
])
def test_fresh_installer_action_publishes_required_command(plugin: str, installer: str, action: str) -> None:
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("Bash unavailable")
    source = SCENARIO.read_text(encoding="utf-8")
    selection = source[source.index('case "$PLUGIN" in'):source.index('\nphase 0 ')]
    result = subprocess.run(
        [bash, "-c", 'set -eu\nPLUGIN="$1"\n' + selection
         + '\nprintf "%s\\n%s\\n" "$INSTALLER" "$INSTALL_ACTION"', "scenario-selection", plugin],
        capture_output=True, text=True, timeout=10,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == "nt" else 0,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [installer, action]


def _version_witness(plugin: str, version_command: str, reported: str) -> subprocess.CompletedProcess[str]:
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("Bash unavailable")
    generation = "1.2.3+source." + "a" * 40 + "." + "0" * 16
    source = SCENARIO.read_text(encoding="utf-8")
    start = source.index("    _verify_source_version() {")
    function = source[start:source.index("\n    }\n", start) + len("\n    }\n")]
    return subprocess.run(
        [bash, "-c", 'set -eu\nGENERATION="$1"\nfixture_report="$2"\n'
         'PLUGIN="$3"\nversion_command="$4"\n'
         'bash() { [ "$1" = -lc ] && [ "$2" = "$version_command" ] || return 2; '
         'printf "%s" "$fixture_report"; }\n' + function
         + "\n_verify_source_version", "source-version", generation,
         reported.format(plugin=plugin, generation=generation), plugin, version_command],
        capture_output=True, text=True, timeout=10,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == "nt" else 0,
    )


@pytest.mark.skipif(os.name == "nt", reason="native POSIX scenario")
@pytest.mark.parametrize(("plugin", "version_command"), [
    ("agent-codespaces", "agent-codespaces version"),
    ("agent-dispatch", "agent-dispatch --version"),
    ("agent-logger", "agent-logger version"),
    ("agent-vault", "agent-vault --version"),
    ("agent-worktrees", "agent-worktrees --version"),
])
@pytest.mark.parametrize(("reported", "accepted"), [
    ("{plugin} {generation}", True),
    ("{plugin} {generation} (abcdef01)", True),
    ("{plugin}\n{generation}", True),
    ("{plugin}\r\n{generation}\r\n(abcdef01)", True),
    ("{plugin} {generation}0 (abcdef01)", False),
    ("{plugin}\n{generation}0", False),
    ("{plugin} 1.2.3 (abcdef01)", False),
    ("{plugin}\n1.2.3", False),
    ("other-command\n{generation}", False),
])
def test_source_version_witness_matches_the_exact_command_field(plugin: str, version_command: str, reported: str, accepted: bool) -> None:
    result = _version_witness(plugin, version_command, reported)
    assert (result.returncode == 0) is accepted, result.stdout + result.stderr


@pytest.mark.skipif(os.name == "nt", reason="native POSIX scenario")
def test_source_version_witness_accepts_argparse_wrapping(capsys: pytest.CaptureFixture[str]) -> None:
    generation = "1.2.3+source." + "a" * 40 + "." + "0" * 16
    parser = argparse.ArgumentParser(
        formatter_class=lambda prog: argparse.HelpFormatter(prog, width=len(generation) + 1),
    )
    parser.add_argument("--version", action="version", version=f"agent-dispatch {generation}")
    with pytest.raises(SystemExit) as exited:
        parser.parse_args(["--version"])
    assert exited.value.code == 0
    reported = capsys.readouterr().out
    assert reported.splitlines() == ["agent-dispatch", generation]
    result = _version_witness("agent-dispatch", "agent-dispatch --version", reported)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(os.name == "nt", reason="native POSIX scenario")
@pytest.mark.parametrize(("reported", "accepted"), [
    ("{generation}", True),
    ("{generation}\r\n", True),
    ("{generation} unexpected", False),
    ("{generation}\nunexpected", False),
    ("agent-index {generation}", False),
    ("agent-index\n{generation}", False),
    ("1.2.3", False),
])
def test_index_source_version_witness_requires_the_exact_bare_generation(reported: str, accepted: bool) -> None:
    result = _version_witness("agent-index", "agent-index version", reported)
    assert (result.returncode == 0) is accepted, result.stdout + result.stderr
