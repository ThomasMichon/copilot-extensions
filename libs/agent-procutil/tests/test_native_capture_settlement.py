"""Model capture settlement failures without signalling any process group."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest

CAPTURE = Path(__file__).resolve().parents[1] / "src/agent_procutil/native_capture.sh"


@pytest.mark.portfolio_tier("T3")
@pytest.mark.effect("process")
@pytest.mark.skipif(os.name == "nt", reason="POSIX shell settlement diagnostics")
@pytest.mark.parametrize("condition,code,reason", [
    ("observation-unavailable", 1, "group-observation-unavailable: Operation not permitted"),
    ("transient-permission", 0, "settled"),
    ("interrupted-absence", 1, "group-observation-unavailable: Operation not permitted"),
    ("group-present", 1, "group-present-at-cleanup-deadline"),
    ("directory-retained", 1, "private-directory-retained"),
    ("settled", 0, "settled"),
])
def test_settlement_diagnostic_retains_failure_and_original_observation(
    tmp_path: Path, condition: str, code: int, reason: str,
) -> None:
    bash = shutil.which("bash")
    assert bash
    directory = tmp_path / "capture"
    if condition == "directory-retained":
        directory.mkdir()
    script = r'''
set -euo pipefail
. "$1"
condition="$2"
__native_capture_directory="$3"
__native_capture_pid=424242
__native_capture_settlement_reason=not-started
poll=0
builtin() {
    [[ "$*" == "kill -0 -- -424242" ]] || exit 99
    if [[ "$condition" == group-present ]]; then return 0; fi
    if [[ "$condition" == observation-unavailable ||
          "$condition:$poll" == transient-permission:1 ||
          "$condition:$poll" == interrupted-absence:1 ||
          "$condition:$poll" == interrupted-absence:3 ]]; then
        printf 'Operation not permitted\n' >&2
    else
        printf 'No such process\n' >&2
    fi
    return 1
}
sleep() {
    poll=$((poll + 1))
    if [[ "$condition" == group-present || "$condition" == observation-unavailable ||
          "$condition:$poll" == interrupted-absence:4 ]]; then
        SECONDS=$((SECONDS + 10))
    fi
    return 0
}
wait() { return 0; }
exec 8>/dev/null
code=0
_native_capture_settle || code=$?
printf '%s|%s|%s\n' "$code" "$__native_capture_settlement_reason" "$poll"
'''
    result = subprocess.run(
        [bash, "-c", script, "settlement-control", str(CAPTURE), condition, str(directory)],
        capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    outcome, polls = result.stdout.strip().rsplit("|", 1)
    assert outcome == f"{code}|{reason}"
    if condition == "transient-permission":
        assert polls == "3"
    if condition == "interrupted-absence":
        assert polls == "4"
    assert directory.exists() is (condition == "directory-retained")


@pytest.mark.portfolio_tier("T3")
@pytest.mark.effect("process")
@pytest.mark.skipif(os.name == "nt", reason="POSIX native capture diagnostic")
def test_capture_caller_emits_settlement_reason_after_real_cleanup(tmp_path: Path) -> None:
    bash = shutil.which("bash")
    assert bash
    capture = tmp_path / "capture.sh"
    text = CAPTURE.read_text(encoding="utf-8")
    assert text.count("_native_capture_settle() {") == 1
    capture.write_text(text.replace(
        "_native_capture_settle() {", "_fixture_capture_settle() {", 1,
    ) + """
_native_capture_settle() {
    _fixture_capture_settle "$@" || return
    __native_capture_settlement_reason=fixture-unconfirmed
    return 1
}
""", encoding="utf-8")
    script = r'''
set -euo pipefail
. "$1"
code=0
capture_native_process 5 /bin/sh -c 'printf captured' || code=$?
printf '%s\n' "$code"
'''
    result = subprocess.run(
        [bash, "-c", script, "capture-diagnostic-control", str(capture)],
        env={**os.environ, "TMPDIR": str(tmp_path)},
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == "125\n"
    assert "Native capture cleanup is unconfirmed:" in result.stderr
    assert "(fixture-unconfirmed)" in result.stderr
    assert not list(tmp_path.glob("native-capture.*"))
