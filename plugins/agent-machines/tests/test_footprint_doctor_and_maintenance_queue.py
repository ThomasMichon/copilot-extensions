"""Tests for report-first footprint/config doctor and carrier maintenance queue."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from agent_machines import __main__ as cli
from agent_machines import footprint_doctor, maintenance_queue


def test_footprint_doctor_detects_all_local_and_repo_rules(tmp_path: Path) -> None:
    home = tmp_path / "home"
    suite = home / ".copilot-extensions"
    suite.mkdir(parents=True)
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")

    # FP-REG-001: legacy repos.yaml has repo absent from suite registry.
    (suite / "registry").mkdir(parents=True)
    (suite / "registry" / "repos.yaml").write_text("repos:\n  alpha:\n    class: worktree\n", encoding="utf-8")
    (home / ".agent-worktrees").mkdir(parents=True)
    (home / ".agent-worktrees" / "repos.yaml").write_text(
        "repos:\n  alpha:\n    class: worktree\n  beta:\n    class: worktree\n",
        encoding="utf-8",
    )

    # FP-CACHE-001: legacy vault cache exists while new-footprint cache is absent.
    legacy_cache = home / ".agent-vault" / "cache"
    legacy_cache.mkdir(parents=True)
    (legacy_cache / "old.enc").write_bytes(b"legacy-ciphertext")

    # FP-DOOR-001: app installed under <suite>/apps/agent-vault without a command door.
    (suite / "apps" / "agent-vault").mkdir(parents=True)

    # FP-SVC-001: legacy service unit referencing ~/.agent-vault.
    unit = tmp_path / "agent-vault.service"
    unit.write_text("[Service]\nExecStart=/home/user/.agent-vault/bin/agent-vault\n", encoding="utf-8")

    # REPO-CFG-001 & REPO-CFG-002: deprecated .github/agents/*.mcp.yaml + legacy dot-path.
    repo = tmp_path / "harness-repo"
    (repo / ".github" / "agents").mkdir(parents=True)
    (repo / ".github" / "agents" / "demo.mcp.yaml").write_text("server:\n  type: http\n", encoding="utf-8")
    (repo / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "kpdb": "~/.agent-vault/secrets.kdbx"}),
        encoding="utf-8",
    )

    env = {
        "AGENT_VAULT_BIND_PORT": "29994",
        "AGENT_VAULT_HOME": str(home / ".agent-vault"),
    }
    report = footprint_doctor.run_footprint_doctor(
        home=home,
        suite_root=suite,
        repos=[repo],
        env=env,
        service_manifests=[unit],
    )
    assert report.ok is False
    rule_ids = {item.rule_id for item in report.findings}
    assert rule_ids == {
        "FP-ENV-001",
        "FP-REG-001",
        "FP-CACHE-001",
        "FP-DOOR-001",
        "FP-SVC-001",
        "REPO-CFG-001",
        "REPO-CFG-002",
    }
    authorities = {item.rule_id: item.authority for item in report.findings}
    assert authorities["FP-CACHE-001"] == "operator-ceremony"
    assert authorities["FP-REG-001"] == "safe-auto"
    assert authorities["REPO-CFG-001"] == "pr-codemod"

    # Clean host produces zero findings and ok=True.
    ext = ".ps1" if sys.platform == "win32" else ""
    (home / ".local" / "bin").mkdir(parents=True)
    (home / ".local" / "bin" / f"agent-vault{ext}").write_text("# door\n", encoding="utf-8")
    (suite / "apps" / "agent-vault" / "cache").mkdir(parents=True)
    (suite / "apps" / "agent-vault" / "cache" / "credential-cache.enc").write_bytes(b"ok")
    (home / ".agent-worktrees" / "repos.yaml").unlink()
    clean = footprint_doctor.run_footprint_doctor(home=home, suite_root=suite, repos=[], env={})
    assert clean.ok is True
    assert clean.findings == ()


def test_maintenance_queue_integrity_execution_interrupted_reconcile_and_expiry(
    tmp_path: Path,
) -> None:
    carrier = tmp_path / "carrier"
    state_dir = tmp_path / "state"
    marker = tmp_path / "ran.txt"
    script = f"from pathlib import Path\nPath({str(marker)!r}).write_text('done', encoding='utf-8')\nprint('ok-run')\n"

    manifest = maintenance_queue.enqueue_bundle(
        carrier,
        task_id="repair-001",
        target_machine="host-a",
        platform="any",
        entrypoint="run.py",
        files={"run.py": script.encode("utf-8"), "note.txt": b"context"},
        summary="Test mechanical repair",
    )
    assert manifest.task_id == "repair-001"
    # Write-once: duplicate task_id is refused.
    with pytest.raises(maintenance_queue.MaintenanceQueueError, match="already exists"):
        maintenance_queue.enqueue_bundle(
            carrier,
            task_id="repair-001",
            target_machine="host-a",
            platform="any",
            entrypoint="run.py",
            files={"run.py": b"print(1)\n"},
        )

    # Dry-run verifies bundle without executing or removing it.
    preview = maintenance_queue.run_maintain(
        carrier, machine="host-a", platform="windows", state_dir=state_dir, apply=False,
    )
    assert preview["ok"] is True
    assert preview["outcomes"][0]["status"] == "pending-verified"
    assert not marker.exists()

    # Simulated prior crash (in-progress marker without receipt) refuses blind replay.
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "repair-001.in-progress.json").write_text('{"task_id":"repair-001"}\n', encoding="utf-8")
    blocked = maintenance_queue.run_maintain(
        carrier, machine="host-a", platform="windows", state_dir=state_dir, apply=True,
    )
    assert blocked["ok"] is False
    assert blocked["outcomes"][0]["status"] == "interrupted-reconcile-required"
    assert not marker.exists()

    # --reconcile-interrupted without explicit --task is refused fail-closed.
    with pytest.raises(maintenance_queue.MaintenanceQueueError, match="--task"):
        maintenance_queue.run_maintain(
            carrier,
            machine="host-a",
            platform="windows",
            state_dir=state_dir,
            apply=True,
            reconcile_interrupted=True,
        )

    # Explicit --reconcile-interrupted + --task runs from immutable staging snapshot,
    # writes write-once receipt, and clears pending.
    applied = maintenance_queue.run_maintain(
        carrier,
        machine="host-a",
        platform="windows",
        state_dir=state_dir,
        apply=True,
        task_filter="repair-001",
        reconcile_interrupted=True,
    )
    assert applied["ok"] is True
    assert applied["outcomes"][0]["status"] == "completed"
    assert applied["outcomes"][0]["exit_code"] == 0
    assert "ok-run" in applied["outcomes"][0]["stdout_tail"]
    assert marker.read_text(encoding="utf-8") == "done"
    assert maintenance_queue.list_pending_bundles(carrier, "host-a") == []
    receipts = maintenance_queue.read_receipts(carrier, "host-a")
    assert len(receipts) == 1
    assert receipts[0]["task_id"] == "repair-001"

    # Tampered bundle fails SHA-256 verification and is not executed.
    maintenance_queue.enqueue_bundle(
        carrier,
        task_id="tampered-002",
        target_machine="host-a",
        platform="any",
        entrypoint="run.py",
        files={"run.py": b"print('clean')\n"},
    )
    tampered_dir = carrier / "pending" / "host-a" / "tampered-002"
    (tampered_dir / "run.py").write_bytes(b"print('evil')\n")
    tampered_res = maintenance_queue.run_maintain(
        carrier, machine="host-a", platform="windows", state_dir=state_dir, apply=True,
    )
    assert tampered_res["ok"] is False
    assert tampered_res["outcomes"][0]["status"] == "invalid-bundle"

    # Expired bundle records an expired receipt and clears pending without executing.
    maintenance_queue.enqueue_bundle(
        carrier,
        task_id="expired-003",
        target_machine="host-a",
        platform="any",
        entrypoint="run.py",
        files={"run.py": b"raise SystemExit(99)\n"},
        expires_at="2020-01-01T00:00:00+00:00",
    )
    exp_res = maintenance_queue.run_maintain(
        carrier,
        machine="host-a",
        platform="windows",
        state_dir=state_dir,
        apply=True,
        task_filter="expired-003",
    )
    assert exp_res["ok"] is True
    assert exp_res["outcomes"][0]["status"] == "expired"
    assert not (carrier / "pending" / "host-a" / "expired-003").exists()

    # Case-colliding or drive-qualified file names are refused on enqueue.
    with pytest.raises(maintenance_queue.MaintenanceQueueError, match="case-colliding"):
        maintenance_queue.enqueue_bundle(
            carrier,
            task_id="case-004",
            target_machine="host-a",
            platform="any",
            entrypoint="run.py",
            files={"run.py": b"1", "Run.py": b"2"},
        )
    with pytest.raises(maintenance_queue.MaintenanceQueueError, match="bundle relative path"):
        maintenance_queue.enqueue_bundle(
            carrier,
            task_id="drive-005",
            target_machine="host-a",
            platform="any",
            entrypoint="C:run.py",
            files={"C:run.py": b"1"},
        )

    # Corrupt/mismatched existing receipt refuses to clear pending work.
    maintenance_queue.enqueue_bundle(
        carrier,
        task_id="bad-rec-006",
        target_machine="host-a",
        platform="any",
        entrypoint="run.py",
        files={"run.py": b"print(1)\n"},
    )
    bad_receipt = carrier / "receipts" / "host-a" / "bad-rec-006.receipt.json"
    bad_receipt.parent.mkdir(parents=True, exist_ok=True)
    bad_receipt.write_text('{"schema":"wrong","task_id":"other"}\n', encoding="utf-8")
    bad_res = maintenance_queue.run_maintain(
        carrier,
        machine="host-a",
        platform="windows",
        state_dir=state_dir,
        apply=True,
        task_filter="bad-rec-006",
    )
    assert bad_res["ok"] is False
    assert bad_res["outcomes"][0]["status"] == "invalid-receipt"
    assert (carrier / "pending" / "host-a" / "bad-rec-006").is_dir()


def test_cli_doctor_footprint_queue_and_maintain_roundtrip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for var in ("AGENT_VAULT_BIND_PORT", "AGENT_VAULT_HOME", "AGENT_WORKTREES_HOME", "AGENT_MCP_HOME"):
        monkeypatch.delenv(var, raising=False)
    home = tmp_path / "home"
    suite = home / ".copilot-extensions"
    suite.mkdir(parents=True)
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")

    rc = cli.main(["doctor-footprint", "--home", str(home), "--suite-root", str(suite), "--json"])
    assert rc == 0
    doc_out = json.loads(capsys.readouterr().out)
    assert doc_out["schema"] == "agent-machines.footprint-doctor"
    assert doc_out["ok"] is True

    carrier = tmp_path / "carrier"
    state_dir = tmp_path / "state"
    script_file = tmp_path / "check.py"
    script_file.write_text("print('cli-roundtrip-ok')\n", encoding="utf-8")

    assert cli.main([
        "queue", "enqueue",
        "--carrier", str(carrier),
        "--task-id", "cli-001",
        "--machine", "host-b",
        "--script", str(script_file),
        "--json",
    ]) == 0
    enq = json.loads(capsys.readouterr().out)
    assert enq["task_id"] == "cli-001"

    assert cli.main([
        "queue", "list", "--carrier", str(carrier), "--machine", "host-b", "--json",
    ]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["pending"][0]["valid"] is True

    assert cli.main([
        "maintain",
        "--carrier", str(carrier),
        "--machine", "host-b",
        "--state-dir", str(state_dir),
        "--apply",
        "--json",
    ]) == 0
    maint = json.loads(capsys.readouterr().out)
    assert maint["ok"] is True
    assert maint["outcomes"][0]["status"] == "completed"

    assert cli.main([
        "queue", "receipts", "--carrier", str(carrier), "--machine", "host-b", "--json",
    ]) == 0
    rec = json.loads(capsys.readouterr().out)
    assert rec["receipts"][0]["task_id"] == "cli-001"
