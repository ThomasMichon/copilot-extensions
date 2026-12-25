"""Published target receipts must not turn failed updates into install retries."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from agent_worktrees import reconcile, update_events, update_runtime, update_runtime_plan

pytestmark = pytest.mark.real_installer_processes


@pytest.mark.parametrize("published", [True, False])
def test_update_preserves_failed_published_target_without_install_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, published: bool,
) -> None:
    script = tmp_path / "update.py"
    receipt = tmp_path / "receipt"
    retry = tmp_path / "install-retry"
    script.write_text(
        "import pathlib, sys\n"
        "receipt, retry = map(pathlib.Path, sys.argv[1:3])\n"
        "if sys.argv[3] == 'install':\n"
        "    retry.write_text('retried')\n"
        "    receipt.write_text('2.0.0')\n"
        "    sys.exit(0)\n"
        "if sys.argv[4] == 'True': receipt.write_text('2.0.0')\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        reconcile, "runtime_deployed_version",
        lambda *a, **k: receipt.read_text() if receipt.exists() else None,
    )
    command = (sys.executable, str(script), str(receipt), str(retry))
    step = update_runtime_plan.RuntimeUpdateStep(
        "agent-example", "runtime_reconcile", tmp_path,
        environment=dict(os.environ), runtime_root=tmp_path, target_version="2.0.0",
        argv=(*command, "update", str(published)),
        fallback_argv=(*command, "install"), deadline_s=20,
    )
    status = update_runtime._execute_runtime_step(step)
    if published:
        assert status == "installer exited 1"
        assert not retry.exists()
        assert update_events.classify_status(status)[0] != "verified_current"
    else:
        assert status == "OK (installed)"
        assert retry.read_text() == "retried"
