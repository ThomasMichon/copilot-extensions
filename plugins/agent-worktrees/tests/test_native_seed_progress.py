"""Native seed phases outlast slow hosts but not stalled or runaway backends."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any

import pytest

from agent_procutil.owned_process import run_caller_owned

pytestmark = [
    pytest.mark.guard,
    pytest.mark.skipif(os.name != "nt" or shutil.which("pwsh") is None, reason="Native PowerShell required"),
]

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "native-seed-boundary.ps1"
REPLY = (
    "print(json.dumps({'version':1,'argv':['copilot'],'environment':None,"
    "'attempt_id':'a'*32,'resolution_id':'b'*32,'operation_id':'c'*32,'parent_id':None}))\n"
)


def _literal(value: Path | str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _phase(tmp_path: Path, body: str) -> tuple[str, dict[str, Any]]:
    pwsh = shutil.which("pwsh")
    assert pwsh is not None
    bootstrap = tmp_path / "provider.py"
    bootstrap.write_text("import json,time\n" + body, encoding="utf-8")
    driver = tmp_path / "phase.ps1"
    driver.write_text(
        f". {_literal(SCRIPT)}\n"
        f"$runtime=@{{Python={_literal(sys.executable)};Bootstrap={_literal(bootstrap)}}}\n"
        "$watch=[Diagnostics.Stopwatch]::StartNew()\n"
        f"$reply=Invoke-AwNativeSeedPhase {_literal(tmp_path)} @('--phase','prepare','--','copilot') "
        "-Runtime $runtime\n"
        "@{reply=$reply;elapsed=$watch.Elapsed.TotalSeconds} | ConvertTo-Json -Compress -Depth 5\n",
        encoding="utf-8",
    )
    result = run_caller_owned(
        [pwsh, "-NoProfile", "-NoLogo", "-File", str(driver)],
        cwd=tmp_path, timeout=50, max_stdout_bytes=65536, max_stderr_bytes=65536,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stderr, json.loads(result.stdout)


@pytest.mark.timeout(60)
def test_finite_phase_keeps_a_starved_backend_that_still_makes_progress(tmp_path: Path) -> None:
    stderr, reply = _phase(tmp_path, (
        "end=time.monotonic()+13\n"
        "while time.monotonic()<end:\n"
        "    burst=time.monotonic()+0.05\n"
        "    while time.monotonic()<burst: pass\n"
        "    time.sleep(0.2)\n"
        + REPLY
    ))
    assert reply["reply"] is not None, stderr
    assert reply["reply"]["argv"] == ["copilot"]
    assert reply["elapsed"] >= 13
    assert "Native backend phase" not in stderr


@pytest.mark.timeout(60)
def test_finite_phase_still_kills_a_runaway_backend_at_its_cpu_budget(tmp_path: Path) -> None:
    stderr, reply = _phase(tmp_path, "while True: pass\n")
    assert reply["reply"] is None
    assert 10 <= reply["elapsed"] < 25
    assert "used 10 seconds of CPU" in stderr
