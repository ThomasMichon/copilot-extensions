"""Windows cold-start timeout headroom and contract-probe timeout vs unsupported tests."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

import pytest
from agent_procutil.owned_process import run_caller_owned

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "native-seed-boundary.ps1"

pytestmark = [
    pytest.mark.guard,
    pytest.mark.skipif(
        os.name != "nt" or shutil.which("pwsh") is None,
        reason="Native Windows PowerShell 7 required",
    ),
]


def _pwsh() -> str:
    found = shutil.which("pwsh")
    assert found is not None
    return found


def _literal(value: Path | str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def test_phase_timeout_selection_grants_cold_start_headroom_only_to_discovery_and_prepare(
    tmp_path: Path,
) -> None:
    cases = [
        (["--describe-contract"], 30000),
        (["--phase", "prepare"], 30000),
        (["--phase=prepare"], 30000),
        (["--phase", "prepare", "--backend-mode", "headed-live-owner-v1", "--", "copilot"], 30000),
        (["--phase=prepare", "--backend-mode=headed-live-owner-v1", "--", "copilot"], 30000),
        (["--phase", "admit"], 10000),
        (["--phase", "spawned"], 10000),
        (["--phase", "returned"], 10000),
        (["--phase", "spawn-failed"], 10000),
        (["--phase", "setup"], 10000),
        (
            [
                "--phase", "returned", "--", "copilot",
                "--phase", "prepare", "--describe-contract",
                "--backend-mode", "headed-live-owner-v1",
            ],
            10000,
        ),
        (["--record", "--describe-contract", "--phase", "returned"], 10000),
        ([], 10000),
    ]
    lines = [f". {_literal(SCRIPT)}", "$results=@("]
    for arguments, _expected in cases:
        arg_expr = ",".join(_literal(value) for value in arguments)
        lines.append(f"  (Get-AwNativeSeedPhaseTimeout -Arguments @({arg_expr}))")
    lines.append(")")
    lines.append("ConvertTo-Json -InputObject $results -Compress")
    driver = tmp_path / "timeouts.ps1"
    driver.write_text("\n".join(lines) + "\n", encoding="utf-8")
    result = run_caller_owned(
        [_pwsh(), "-NoProfile", "-NoLogo", "-File", str(driver)],
        cwd=tmp_path, timeout=15, max_stdout_bytes=8192, max_stderr_bytes=8192,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout) == [expected for _arguments, expected in cases]


def test_describe_contract_cold_start_succeeds_past_ten_seconds(tmp_path: Path) -> None:
    bootstrap = tmp_path / "slow-contract.py"
    bootstrap.write_text(
        "import json,time\n"
        "time.sleep(11)\n"
        "print(json.dumps({'contract':'agent-worktrees.native-seed','version':1,"
        "'backend_preparation_modes':['headed-live-owner-v1'],"
        "'backend_process_receipts':['headed-native-child-v1']}))\n",
        encoding="utf-8",
    )
    driver = tmp_path / "slow-contract.ps1"
    driver.write_text(
        f". {_literal(SCRIPT)}\n"
        f"$runtime=@{{Python={_literal(sys.executable)};Bootstrap={_literal(bootstrap)}}}\n"
        "$diag=@{}\n$watch=[Diagnostics.Stopwatch]::StartNew()\n"
        f"$supported=Test-AwHeadedPreparation {_literal(tmp_path)} $runtime -Diagnostics $diag\n"
        "$watch.Stop()\n"
        "@{supported=$supported;elapsed=$watch.Elapsed.TotalSeconds;diag=$diag} | "
        "ConvertTo-Json -Compress -Depth 5\n",
        encoding="utf-8",
    )
    result = run_caller_owned(
        [_pwsh(), "-NoProfile", "-NoLogo", "-File", str(driver)],
        cwd=tmp_path, timeout=45, max_stdout_bytes=65536, max_stderr_bytes=65536,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["supported"] is True, result.stderr
    assert payload["diag"]["status"] == "supported"
    assert 11 <= payload["elapsed"] < 25
    assert not result.stderr


def test_describe_contract_timeout_fails_without_downgrade_replay_or_cache_poisoning(
    tmp_path: Path,
) -> None:
    observed = tmp_path / "observed-phases.jsonl"
    backend_marker = tmp_path / "backend-started"
    sleep_flag = tmp_path / "should-sleep"
    sleep_flag.write_text("1", encoding="utf-8")
    setup_log = tmp_path / "probe-timeout.log"
    bootstrap = tmp_path / "timeout-contract.py"
    bootstrap.write_text(
        "import json,sys,time\nfrom pathlib import Path\n"
        f"with Path({str(observed)!r}).open('a',encoding='utf-8') as out:\n"
        "    out.write(json.dumps(sys.argv[1:])+'\\n')\n"
        "if '--describe-contract' in sys.argv:\n"
        f"    if Path({str(sleep_flag)!r}).exists():\n"
        "        time.sleep(10)\n"
        "    print(json.dumps({'contract':'agent-worktrees.native-seed','version':1,"
        "'backend_preparation_modes':['headed-live-owner-v1'],"
        "'backend_process_receipts':['headed-native-child-v1']}))\n"
        "    raise SystemExit(0)\n"
        "raise SystemExit(99)\n",
        encoding="utf-8",
    )
    marker_code = (
        f"from pathlib import Path; Path({str(backend_marker)!r}).write_text('ran')"
    )
    driver = tmp_path / "contract-timeout.ps1"
    driver.write_text(
        f". {_literal(SCRIPT)}\n"
        f"$env:WORKTREE_SETUP_LOG={_literal(setup_log)}\n"
        "function Get-AwNativeSeedPhaseTimeout { param([string[]]$Arguments) return 1000 }\n"
        "function Get-AwNativeSeedRuntime { param([string]$Root)\n"
        f"  return @{{Python={_literal(sys.executable)};Bootstrap={_literal(bootstrap)}}}\n"
        "}\n"
        f"$code=Invoke-AwNativeSeedBackend -Root {_literal(tmp_path)} "
        f"-Record {_literal(tmp_path / 'record.yaml')} "
        f"-Command @({_literal(sys.executable)},'-c',{_literal(marker_code)})\n"
        "$cachedAfterTimeout=$script:AwNativeSeedContracts.Count\n"
        f"Remove-Item -LiteralPath {_literal(sleep_flag)} -Force\n"
        "$retryDiag=@{}\n"
        f"$rt=Get-AwNativeSeedRuntime {_literal(tmp_path)}\n"
        f"$recovered=Test-AwHeadedPreparation {_literal(tmp_path)} $rt -Diagnostics $retryDiag\n"
        "@{code=$code;cached_after_timeout=$cachedAfterTimeout;"
        "recovered=$recovered;retry_status=$retryDiag['status']} | ConvertTo-Json -Compress\n",
        encoding="utf-8",
    )
    result = run_caller_owned(
        [_pwsh(), "-NoProfile", "-NoLogo", "-File", str(driver)],
        cwd=tmp_path, timeout=30, max_stdout_bytes=65536, max_stderr_bytes=65536,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["code"] == 3
    assert payload["cached_after_timeout"] == 0
    assert payload["recovered"] is True
    assert payload["retry_status"] == "supported"
    assert not backend_marker.exists()
    calls = [json.loads(line) for line in observed.read_text(encoding="utf-8").splitlines()]
    # Exactly one timed-out probe during Invoke-AwNativeSeedBackend (no prepare downgrade/replay),
    # followed by the explicit post-recovery probe proving the cache was not poisoned.
    assert len(calls) == 2
    assert all("--describe-contract" in call and "--phase" not in call for call in calls)
    assert "Native backend phase timed out after 1 seconds" in result.stderr
    assert (
        "Native backend contract probe timed out after 1 seconds; "
        "cannot determine headed preparation support; no backend started; "
        "do not automatically retry."
    ) in result.stderr
    assert setup_log.read_text(encoding="utf-8") == result.stderr


@pytest.mark.parametrize(
    ("contract_mode", "expect_headed"),
    [
        ("unsupported-contract", False),
        ("unsupported-legacy-exit", False),
        ("supported-normal", True),
    ],
)
def test_describe_contract_unsupported_vs_normal_supported_path_unchanged(
    tmp_path: Path, contract_mode: str, expect_headed: bool,
) -> None:
    observed = tmp_path / "observed-phases.jsonl"
    backend_marker = tmp_path / "backend-ran"
    backend_code = (
        f"from pathlib import Path; "
        f"Path({str(backend_marker)!r}).write_text('ok', encoding='utf-8')"
    )
    backend_argv = [sys.executable, "-c", backend_code]
    bootstrap = tmp_path / "provider.py"
    bootstrap.write_text(
        "import json,sys\nfrom pathlib import Path\n"
        f"with Path({str(observed)!r}).open('a',encoding='utf-8') as out:\n"
        "    out.write(json.dumps(sys.argv[1:])+'\\n')\n"
        "if '--describe-contract' in sys.argv:\n"
        f"    mode = {contract_mode!r}\n"
        "    if mode == 'unsupported-legacy-exit':\n"
        "        sys.stderr.write('unrecognized arguments: --describe-contract\\n')\n"
        "        raise SystemExit(2)\n"
        "    modes = ['headed-live-owner-v1'] if mode == 'supported-normal' else []\n"
        "    receipts = ['headed-native-child-v1'] if mode == 'supported-normal' else []\n"
        "    print(json.dumps({'contract':'agent-worktrees.native-seed','version':1,"
        "'backend_preparation_modes':modes,'backend_process_receipts':receipts}))\n"
        "    raise SystemExit(0)\n"
        "phase = sys.argv[sys.argv.index('--phase') + 1]\n"
        "if phase == 'prepare':\n"
        f"    print(json.dumps({{'version':1,'argv':{backend_argv!r},'environment':None,"
        "'attempt_id':'a'*32,'resolution_id':'b'*32,'operation_id':'c'*32,'parent_id':None}))\n"
        "else:\n"
        "    print(json.dumps({'recorded':True}))\n",
        encoding="utf-8",
    )
    driver = tmp_path / "normal-vs-unsupported.ps1"
    driver.write_text(
        f". {_literal(SCRIPT)}\n"
        "function Get-AwNativeSeedRuntime { param([string]$Root)\n"
        f"  return @{{Python={_literal(sys.executable)};Bootstrap={_literal(bootstrap)}}}\n"
        "}\n"
        f"$code=Invoke-AwNativeSeedBackend -Root {_literal(tmp_path)} "
        f"-Record {_literal(tmp_path / 'record.yaml')} -Command @('copilot')\n"
        "@{code=$code;cached=@($script:AwNativeSeedContracts.Values)} | "
        "ConvertTo-Json -Compress\n",
        encoding="utf-8",
    )
    result = run_caller_owned(
        [_pwsh(), "-NoProfile", "-NoLogo", "-File", str(driver)],
        cwd=tmp_path, timeout=30, max_stdout_bytes=65536, max_stderr_bytes=65536,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["code"] == 0, result.stderr
    assert payload["cached"] == [expect_headed]
    assert backend_marker.read_text(encoding="utf-8") == "ok"
    calls = [json.loads(line) for line in observed.read_text(encoding="utf-8").splitlines()]
    prepare_calls = [c for c in calls if "--phase" in c and c[c.index("--phase") + 1] == "prepare"]
    assert len(prepare_calls) == 1
    if expect_headed:
        assert "--backend-mode" in prepare_calls[0]
        mode_val = prepare_calls[0][prepare_calls[0].index("--backend-mode") + 1]
        assert mode_val == "headed-live-owner-v1"
    else:
        assert "--backend-mode" not in prepare_calls[0]
