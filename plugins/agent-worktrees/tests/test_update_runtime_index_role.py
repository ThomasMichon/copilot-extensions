"""The update planner's Index role probe runs in-process without spawning Python."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import update_runtime_plan


def test_index_role_resolution_runs_in_process_and_prefers_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = tmp_path / "agent-index"
    (payload / "scripts").mkdir(parents=True)
    host, client = tmp_path / "host", tmp_path / "client"
    host.mkdir()
    client.mkdir()
    (payload / "scripts" / "resolve-activation-role.py").write_text(
        "import argparse, pathlib\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--repo', required=True)\n"
        "p.add_argument('--machine', required=True)\n"
        "a = p.parse_args()\n"
        f"print('host' if pathlib.Path(a.repo).resolve() == pathlib.Path({str(host)!r}).resolve() else 'client')\n",
        encoding="utf-8",
    )

    def _forbid_spawn(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"unexpected subprocess spawn during preflight: {args!r}")

    monkeypatch.setattr(subprocess, "run", _forbid_spawn)
    selected = update_runtime_plan._index_repository(
        payload, client, (client, host), {"AGENT_INDEX_MACHINE": "fixture"},
    )
    assert selected == host.resolve()


def test_vault_inactive_runs_in_process_without_spawning_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = tmp_path / "agent-vault"
    project = tmp_path / "repo"
    (payload / "scripts").mkdir(parents=True)
    project.mkdir()
    (payload / "scripts" / "runtime-activation.py").write_text(
        "import json, os\n"
        "state = 'configured' if os.environ.get('TEST_VAULT_ENABLED') == '1' else 'configuration-empty'\n"
        "print(json.dumps({'schema': 'copilot-extensions.module-readiness', 'version': 1, "
        "'module': 'agent-vault/runtime', 'state': state}))\n"
        "raise SystemExit(0 if state == 'configured' else 2)\n",
        encoding="utf-8",
    )

    def _forbid_spawn(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"unexpected subprocess spawn during vault preflight: {args!r}")

    monkeypatch.setattr(subprocess, "run", _forbid_spawn)
    assert update_runtime_plan._vault_inactive(payload, project, {"TEST_VAULT_ENABLED": "0"}) is True
    assert update_runtime_plan._vault_inactive(payload, project, {"TEST_VAULT_ENABLED": "1"}) is False


def test_runtime_footprint_current_verifies_slot_in_process_without_spawning_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    import os
    import shutil

    payload = tmp_path / "agent-example"
    scripts = payload / "scripts"
    scripts.mkdir(parents=True)
    src_vr = Path(__file__).resolve().parents[3] / "libs" / "versioned-runtime"
    for helper in src_vr.glob("versioned_runtime*.py"):
        shutil.copyfile(helper, scripts / helper.name)

    root = tmp_path / "runtime"
    slot = root / "versions" / "1.2.3"
    py = slot / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    py.mkdir(parents=True)
    (py / ("python.exe" if os.name == "nt" else "python")).write_bytes(b"fixture")
    (slot / ".install-complete.json").write_text(
        json.dumps({"version": "1.2.3", "completed_at": "2026-12-29T00:00:00Z", "pid": 42}),
        encoding="utf-8",
    )
    (root / "deploy-manifest.json").write_text(
        json.dumps({"schema_version": 3, "runtime_version": "1.2.3", "source": {"version": "1.2.3"}}),
        encoding="utf-8",
    )
    (root / "current-version").write_text("1.2.3\n", encoding="utf-8")

    def _forbid_spawn(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"unexpected subprocess spawn during footprint probe: {args!r}")

    monkeypatch.setattr(subprocess, "run", _forbid_spawn)
    step = update_runtime_plan.RuntimeUpdateStep(
        name="agent-example",
        phase="runtime_reconcile",
        payload=payload,
        runtime_root=root,
        target_version="1.2.3",
    )
    assert update_runtime_plan._runtime_footprint_current(step) is True

    # Missing completion marker must fail closed (False).
    (slot / ".install-complete.json").unlink()
    assert update_runtime_plan._runtime_footprint_current(step) is False
