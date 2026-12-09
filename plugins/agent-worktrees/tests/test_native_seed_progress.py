"""Native seed phase deadline extends while the backend makes progress."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys

import pytest

from agent_procutil.owned_process import run_caller_owned

pytestmark = [
    pytest.mark.guard,
    pytest.mark.skipif(os.name != "nt" or shutil.which("pwsh") is None, reason="Native PowerShell required"),
]

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "native-seed-boundary.ps1"


def _literal(value: Path | str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


@pytest.mark.timeout(60)
def test_finite_phase_keeps_a_busy_backend_past_the_stall_window(tmp_path: Path) -> None:
    pwsh = shutil.which("pwsh")
    assert pwsh is not None
    bootstrap = tmp_path / "busy-provider.py"
    bootstrap.write_text(
        "import json,time\n"
        "end=time.monotonic()+12\n"
        "while time.monotonic()<end:\n"
        "    sum(range(10000))\n"
        "print(json.dumps({'version':1,'argv':['copilot'],'environment':None,"
        "'attempt_id':'a'*32,'resolution_id':'b'*32,'operation_id':'c'*32,'parent_id':None}))\n",
        encoding="utf-8",
    )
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
    reply = json.loads(result.stdout)
    assert reply["reply"] is not None, result.stderr
    assert reply["reply"]["argv"] == ["copilot"]
    assert reply["elapsed"] >= 12
    assert "timed out" not in result.stderr
